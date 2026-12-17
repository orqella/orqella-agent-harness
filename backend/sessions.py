"""Harness session manager: registry, normalized events, transcripts, drivers."""
import copy
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone

import embedded as embedded_module
import opencode_service
import registry as registry_module
import transcript as transcript_log
from acp import AcpConnection, AcpError, AcpUnavailable, Terminal, _within, sanitized_env
from opencode import activity as opencode_activity
from turns import TurnQueue
from acp_features import validate_form_response

SESSION_VERSION = 1
EVENT_MEMORY_LIMIT = 5000
TRANSCRIPT_MAX_BYTES = 64 * 1024 * 1024
CONTENT_MAX_BYTES = 8 * 1024 * 1024
IDLE_CLOSE_SECONDS = 15 * 60
PROMPT_SESSION_KEYS = ("sessionID", "session_id", "thread_id", "conversation_id")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def local_id(harness_id):
    return f"{harness_id}-{uuid.uuid4().hex[:16]}"


def model_value(value):
    """Normalize a model reference for the UI and persisted session rows."""
    if not isinstance(value, dict):
        return None
    provider = str(value.get("providerID") or value.get("provider") or "").strip()
    model_id = str(value.get("id") or value.get("value") or "").strip()
    label = str(value.get("label") or value.get("name") or "").strip()
    variant = str(value.get("variant") or "").strip()
    if not model_id and not label:
        return None
    if not label:
        label = model_id
    if not model_id:
        model_id = label
    return {
        "id": model_id,
        "label": label,
        "provider": provider,
        "variant": variant,
    }


def model_from_config_options(options):
    """Read the current model from ACP session config options."""
    def rows(values):
        for row in values or []:
            if not isinstance(row, dict):
                continue
            if isinstance(row.get("options"), list):
                yield from rows(row["options"])
            else:
                yield row

    for option in options or []:
        if not isinstance(option, dict):
            continue
        category = str(option.get("category") or "").strip().lower()
        ident = str(option.get("id") or "").strip().lower()
        if category != "model" and ident != "model":
            continue
        current = option.get("currentValue")
        if current is None or isinstance(current, (dict, list)):
            continue
        current = str(current)
        if not current:
            continue
        label = current
        for candidate in rows(option.get("options")):
            if str(candidate.get("value")) == current:
                label = str(candidate.get("name") or candidate.get("label") or current)
                break
        return {"id": current, "label": label, "provider": "", "variant": ""}
    return None


def model_from_models_state(state):
    """Read a legacy ACP models state, when a harness reports one."""
    if not isinstance(state, dict):
        return None
    current = str(state.get("currentModelId") or "").strip()
    if not current:
        return None
    for row in state.get("availableModels") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("modelId") or row.get("id") or "") != current:
            continue
        return model_value(
            {
                "id": current,
                "label": row.get("name") or row.get("label") or current,
            }
        )
    return {"id": current, "label": current, "provider": "", "variant": ""}


def orqella_mcp_servers(config, host_home, binary=None, environ=None):
    """Build the ACP stdio MCP entry for the local Orqella gateway.

    The harness sidecar runs with a sandboxed HOME, so the MCP process gets the
    real host home explicitly. The daemon injects ORQELLA_BIN; the PATH and
    ``~/.cargo/bin`` fallbacks keep source and portable installs working.
    """
    config = config or {}
    if not config.get("orqella_mcp", True):
        return []
    profile = str(config.get("orqella_mcp_profile") or "read").strip().lower()
    if profile not in ("read", "dev"):
        profile = "read"
    environ = os.environ if environ is None else environ
    home = host_home or environ.get("ORQELLA_HOST_HOME") or os.path.expanduser("~")
    search_path = environ.get("PATH")
    candidate = (
        binary
        or environ.get("ORQELLA_BIN")
        or shutil.which("orqella", path=search_path)
    )
    if not candidate:
        names = ["orqella.exe", "orqella"] if os.name == "nt" else ["orqella"]
        for name in names:
            fallback = os.path.join(home, ".cargo", "bin", name)
            if os.path.isfile(fallback):
                candidate = fallback
                break
    if not candidate:
        return []
    command = os.path.abspath(candidate)
    if not os.path.isfile(command) or not os.access(command, os.X_OK):
        return []
    env = [{"name": "HOME", "value": home}]
    if os.name == "nt":
        env.append({"name": "USERPROFILE", "value": home})
    portable = environ.get("ORQELLA_HOME")
    if portable:
        env.append({"name": "ORQELLA_HOME", "value": portable})
    return [
        {
            # Keep a harness-specific label so the managed OpenCode service can
            # install/update it without replacing a user's own `orqella` entry.
            "name": "orqella-harness",
            "command": command,
            "args": ["mcp", "--profile", profile],
            "env": env,
        }
    ]


class Store:
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()

    def path(self, name):
        return os.path.join(self.root, name)

    def read_json(self, name, default):
        try:
            with open(self.path(name), "r", encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            return default

    def write_json(self, name, value):
        os.makedirs(self.root, exist_ok=True)
        target = self.path(name)
        temporary = target + ".tmp"
        with self.lock:
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(value, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)

    def append_jsonl(self, name, value):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with self.lock:
            with open(self.path(name), "a", encoding="utf-8") as handle:
                handle.write(json.dumps(value, separators=(",", ":")) + "\n")

    def open_transcript(self, name):
        if name:
            try:
                return open(self.path(name), "rb")
            except FileNotFoundError:
                pass
        return io.BytesIO()

    def stage_transcript(self, name, events):
        target = self.path(name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        temporary = target + "." + uuid.uuid4().hex + ".tmp"
        try:
            with open(temporary, "xb") as handle:
                for event in events:
                    handle.write(json.dumps(event, separators=(",", ":")).encode() + b"\n")
                    if handle.tell() > TRANSCRIPT_MAX_BYTES:
                        raise ValueError("replayed transcript exceeds the local size limit")
                handle.flush()
                os.fsync(handle.fileno())
            return temporary
        except Exception:
            if os.path.exists(temporary):
                os.remove(temporary)
            raise

    def read_jsonl(self, name, limit=None):
        rows = []
        try:
            with open(self.path(name), "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
                    if limit and len(rows) >= limit:
                        break
        except FileNotFoundError:
            pass
        return rows


class ExecDriver:
    """One-shot command driver for arbitrary harnesses."""

    kind = "exec"

    def __init__(self, manager, entry):
        self.manager = manager
        self.entry = entry
        self.process = None
        self.session_id = None

    def configured(self):
        return bool(self.entry.get("command"))

    def start(self, prompt, cwd):
        from registry import resolve_command

        command, args, source = resolve_command(self.entry, allow_fallback=False)
        if not command:
            raise AcpUnavailable(source or "the custom harness command is not configured")
        replaced = False
        final = []
        for argument in args:
            if "{prompt}" in argument:
                final.append(argument.replace("{prompt}", prompt))
                replaced = True
            else:
                final.append(argument)
        if not replaced:
            final.append(prompt)
        env = sanitized_env(self.manager.host_home())
        for key, value in (self.entry.get("env") or {}).items():
            from acp import resolve_env_value

            resolved = resolve_env_value(value)
            if resolved is not None:
                env[key] = resolved
        self.process = subprocess.Popen(
            [command, *final],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        return self.process

    def cancel(self):
        process = self.process
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, 15)
            except OSError:
                pass


class SessionManager:
    def __init__(self, data_dir, config=None):
        self.module_config = config or {}
        self.data_dir = data_dir
        self.store = Store(data_dir)
        self.host_home_dir = os.environ.get("ORQELLA_HOST_HOME") or os.path.expanduser("~")
        self.lock = threading.RLock()
        self.log_path = self.store.path("sidecar.log")
        self.registry = self._load_registry()
        # An editor left open across a sidecar restart must review the file
        # again. Discovery results are transient and do not change this token.
        self.registry_revision = uuid.uuid4().hex
        self.last_registry_save = None
        self.embedded = embedded_module.EmbeddedTerminals(self)
        self.sessions = {}
        self.events = {}
        self.sequences = {}
        self.subscribers = {}
        self.pending_permissions = {}
        self.terminals = {}
        self.connections = {}
        self._connection_locks = {}
        self._turns = {}
        self.closing = False
        self._starting_turns = set()
        self._turn_started = {}
        self._reattaching = set()
        self.exec_drivers = {}
        self._activity_cache = {"at": 0.0, "value": {}, "available": False}
        self._hidden_rows, self.hidden_sessions = self._load_hidden()
        self._refreshing = set()
        self._service_watch_lock = threading.Lock()
        self._service_threads = {}
        self._service_chunks = {}
        self._service_seen = {}
        self._service_tool_inputs = {}
        self._service_ready = set()
        self._mcp_warned = False
        self._init_transcripts()
        self._init_managed()
        self._load_sessions()
        self._prune_transcripts()
        self._ensure_running_service_mcp()
        if any(self.service_transport(self.entry(row.get("harness"))) for row in self.sessions.values()):
            self._ensure_service_watch()

    # -- configuration -----------------------------------------------------

    def _load_registry(self):
        try:
            with open(self.store.path("harnesses.json"), encoding="utf-8") as handle:
                return registry_module.normalize(json.load(handle))
        except FileNotFoundError:
            default = str(self.module_config.get("default_harness") or "opencode").strip()
            value = registry_module.normalize(registry_module.default_registry(default))
            self.store.write_json("harnesses.json", value)
            return value

    def registry_value(self):
        with self.lock:
            result = copy.deepcopy(registry_module.public_registry(self.registry))
            result["revision"] = self.registry_revision
            result["last_save"] = self.last_registry_save
            for entry in result["harnesses"]:
                status, _ = registry_module.availability(entry, self.allow_adapter_install())
                entry["installed"] = status["installed"]
            return result

    def startup(self):
        """Describe the configured startup destination without loading sessions."""
        with self.lock:
            landing = self.registry.get("landing") or registry_module.LANDING_DEFAULT
            harness_id, _, kind = landing.partition(":")
            entry = self.entry(harness_id) if kind else None
            available = bool(entry) and entry.get("enabled", True) is not False
            if kind == "web":
                available = available and bool((entry.get("web") or {}).get("mount"))
            elif kind == "tui":
                available = available and bool((entry.get("tui") or {}).get("command"))
            else:
                available = False
            if not available:
                return {"landing": registry_module.LANDING_DEFAULT, "kind": "orqella", "harness": None}
            return {
                "landing": landing,
                "kind": kind,
                "harness": {
                    "id": entry["id"],
                    "label": entry.get("label") or entry["id"],
                    "web": entry.get("web"),
                    "tui": entry.get("tui"),
                },
            }

    def set_registry(self, value):
        closing = []
        with self.lock:
            if value.get("revision") != self.registry_revision:
                raise registry_module.RegistryConflict("Agent settings changed. Reload before saving again.")
            save_id = value.get("save_id")
            if save_id is not None and (
                not isinstance(save_id, str) or not re.fullmatch("[0-9a-f]{32}", save_id)
            ):
                raise registry_module.RegistryError("Invalid settings save ID.")
            normalized = registry_module.normalize(value)
            self.store.write_json("harnesses.json", normalized)
            self.registry = normalized
            self.registry_revision = uuid.uuid4().hex
            self.last_registry_save = save_id
            saved = self.registry_value()
            for harness_id, connection in list(self.connections.items()):
                if self.entry(harness_id) != connection.entry:
                    closing.append(self.connections.pop(harness_id))
                    for row in self.sessions.values():
                        if row["harness"] != harness_id:
                            continue
                        if row["status"] in {"working", "waiting", "starting"}:
                            row["status"] = "detached"
                            self._complete_turn(row["id"], False)
                        self._broadcast(row["id"], {"type": "resync"})
        for connection in closing:
            connection.close()
        return saved

    def entry(self, harness_id):
        for item in self.registry.get("harnesses", []):
            if item.get("id") == harness_id:
                return item
        return None

    def service_transport(self, entry):
        return bool(entry) and entry.get("kind") == "acp" and entry.get("transport") == "opencode"

    def ensure_service_mcp(self, entry, start=True):
        """Install the Orqella MCP server into the managed OpenCode service."""
        if not self.service_transport(entry):
            return
        servers = self.mcp_servers()
        if not servers:
            return
        try:
            opencode_service.ensure_mcp(
                entry, self.host_home_dir, servers, start=start
            )
        except Exception as error:
            self.log(f"could not add Orqella MCP to the OpenCode service: {error}")

    def _ensure_running_service_mcp(self):
        """Sync Orqella MCP into an already-running shared OpenCode service."""
        servers = self.mcp_servers()
        for entry in self.registry.get("harnesses", []):
            if not self.service_transport(entry) or not entry.get("enabled", True):
                continue
            try:
                if not opencode_service.healthy(entry, self.host_home_dir):
                    continue
                if servers:
                    opencode_service.ensure_mcp(
                        entry, self.host_home_dir, servers, start=False
                    )
                else:
                    try:
                        opencode_service.remove_mcp(
                            entry, self.host_home_dir, "orqella-harness"
                        )
                    except Exception:
                        pass
            except Exception as error:
                self.log(f"could not sync Orqella MCP to OpenCode: {error}")

    def mcp_servers(self):
        """MCP servers every new or resumed ACP session should connect to."""
        servers = orqella_mcp_servers(
            self.module_config,
            self.host_home_dir,
            binary=os.environ.get("ORQELLA_BIN"),
        )
        if (
            not servers
            and self.module_config.get("orqella_mcp", True)
            and not self._mcp_warned
        ):
            self._mcp_warned = True
            self.log(
                "Orqella MCP binary was not found; harness sessions start without Orqella tools"
            )
        return servers

    def probe(self, harness_id):
        entry = self.entry(harness_id)
        if not entry:
            raise KeyError(harness_id)
        result = registry_module.probe(entry, self.allow_adapter_install())
        result["running"] = harness_id in self.connections and self.connections[harness_id].alive()
        return result

    def harnesses(self):
        output = []
        for entry in self.registry.get("harnesses", []):
            record = {
                **entry,
                "sessions": len([s for s in self.sessions.values() if s.get("harness") == entry["id"]]),
            }
            status, _ = registry_module.availability(entry, self.allow_adapter_install())
            record.update({key: value for key, value in status.items() if key not in record})
            connection = self.connections.get(entry["id"])
            record["running"] = bool(connection and connection.alive())
            output.append(record)
        return {"default": self.registry.get("default"), "harnesses": output}

    def allow_adapter_install(self):
        return bool(self.module_config.get("allow_adapter_install"))

    def retention_days(self):
        try:
            return max(0, min(365, int(self.module_config.get("transcript_retention_days", 30))))
        except (TypeError, ValueError):
            return 30

    def max_sessions(self):
        try:
            return max(1, min(12, int(self.module_config.get("max_concurrent_sessions", 4))))
        except (TypeError, ValueError):
            return 4

    # -- session records ---------------------------------------------------

    def _load_hidden(self):
        raw = self.store.read_json("hidden_sessions.json", {"sessions": []})
        rows = raw.get("sessions") if isinstance(raw, dict) else []
        values = []
        for row in rows or []:
            if not isinstance(row, dict) or not row.get("harness") or not row.get("session_id"):
                continue
            values.append(row)
        return values, {f"{row['harness']}:{row['session_id']}" for row in values}

    def _hide_session(self, harness_id, harness_session_id):
        key = f"{harness_id}:{harness_session_id}"
        if not harness_session_id or key in self.hidden_sessions:
            return
        self.hidden_sessions.add(key)
        self._hidden_rows.append({
            "harness": harness_id,
            "session_id": harness_session_id,
            "at": now(),
        })
        self.store.write_json("hidden_sessions.json", {"sessions": self._hidden_rows})

    def _init_transcripts(self):
        self._generations = {}
        self._replays = {}
        self._service_buffers = {}

    def _generation(self, session_id):
        if session_id not in self._generations:
            self._generations[session_id] = uuid.uuid4().hex
        return self._generations[session_id]

    def _transcript_sequence(self, transcript):
        return transcript_log.last_sequence(self.store.path(transcript)) if transcript else 0

    def _load_sessions(self):
        raw = self.store.read_json("sessions.json", {"version": SESSION_VERSION, "sessions": []})
        rows = raw.get("sessions") if isinstance(raw, dict) else []
        for row in rows or []:
            if isinstance(row, dict) and row.get("id") and not row.get("native"):
                row["status"] = "idle" if row.get("status") in {"working", "waiting", "starting", "idle", "detached"} else row.get("status", "idle")
                if self.service_transport(self.entry(row.get("harness"))):
                    row.pop("phase", None)
                    row["service_needs_sync"] = True
                stored = int(row.get("last_seq") or 0)
                persisted = self._transcript_sequence(row.get("transcript"))
                row["last_seq"] = max(stored, persisted)
                self.sessions[row["id"]] = row
                self.sequences[row["id"]] = row["last_seq"]

    def _save_sessions(self):
        with self.lock:
            rows = sorted((row.copy() for row in self.sessions.values()),
                          key=lambda row: row.get("updated_at", ""), reverse=True)
            self.store.write_json("sessions.json", {"version": SESSION_VERSION, "sessions": rows})

    def _prune_transcripts(self):
        days = self.retention_days()
        if days <= 0:
            return
        cutoff = time.time() - days * 86400
        transcripts = os.path.join(self.data_dir, "transcripts")
        if not os.path.isdir(transcripts):
            return
        for name in os.listdir(transcripts):
            path = os.path.join(transcripts, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    for row in self.sessions.values():
                        if row.get("transcript") == f"transcripts/{name}":
                            row["transcript"] = ""
            except OSError:
                continue
        self._save_sessions()

    def create(self, harness_id, cwd, title="", additional_directories=None):
        entry = self.entry(harness_id)
        if not entry:
            raise ValueError(f"unknown harness `{harness_id}`")
        if not entry.get("enabled", True):
            raise ValueError(f"harness `{harness_id}` is disabled")
        cwd = self.normalize_cwd(cwd)
        if entry["kind"] == "acp":
            with self.lock:
                live = [s for s in self.sessions.values() if s.get("status") in {"starting", "working", "waiting"}]
                if len(live) >= self.max_sessions():
                    raise ValueError(
                        f"{len(live)} sessions are already open; close one or raise the concurrency limit"
                    )
            if self.service_transport(entry):
                self.ensure_service_mcp(entry)
                info = opencode_service.create(entry, self.host_home_dir, cwd, title)
                session_id = str(info.get("id") or "")
                if not session_id:
                    raise ValueError("the harness service did not return a session id")
                row = self._new_row(
                    harness_id,
                    session_id,
                    cwd,
                    title or info.get("title") or "New session",
                )
                row["root_set"] = [cwd]
                row["model"] = model_value(info.get("model"))
                self._ensure_service_watch()
                self._emit(row["id"], {"type": "status", "status": "idle"})
                return self.public_session(row)
            connection = self.connection(harness_id)
            result = connection.new_session(cwd, additional_directories)
            sid = result["sessionId"]
            with self.lock:
                if self.connections.get(harness_id) is not connection:
                    raise ValueError("the agent disconnected while creating this session")
                previous = self.find_by_harness_session(sid, harness_id)
                if previous:
                    # Process-local IDs can be recycled by a fresh agent. Keep
                    # the previous local transcript, but revoke its live route.
                    previous["harness_session_id"] = ""
                    previous["archived"] = True
                    previous["status"] = "idle"
                    self._broadcast(previous["id"], {"type": "resync"})
                row = self._new_row(harness_id, sid, cwd, title)
            row["root_set"] = connection.roots(sid) or [cwd]
            row["capabilities"] = connection.capabilities
            row["agent_info"] = connection.agent_info
            self._apply_session_state(row, result)
            connection.bind_session(sid)
            self._emit(row["id"], {"type": "status", "status": row["status"]})
            self._save_sessions()
            return self.public_session(row)
        if entry["kind"] == "exec":
            row = self._new_row(harness_id, "", cwd, title)
            self._emit(row["id"], {"type": "status", "status": "idle"})
            return self.public_session(row)
        raise ValueError(f"harness `{harness_id}` has an unsupported kind")

    def adopt(self, harness_id, harness_session_id, cwd="", title=""):
        """Index a session the harness already knows about.

        The daemon's conversation viewer carries `{root}`; ACP history rows carry
        their own cwd. A local row is registered before loading so replayed
        history has a transcript to land in. Load is preferred for a new UI
        session because it replays the conversation; resume is for reconnecting
        to a session whose transcript this module already has.
        """
        entry = self.entry(harness_id)
        if not entry or not entry.get("enabled", True) or entry.get("kind") != "acp":
            raise ValueError(f"harness `{harness_id}` is not an ACP harness")
        if not harness_session_id:
            raise ValueError("a session ID is required")
        if f"{harness_id}:{harness_session_id}" in self.hidden_sessions:
            raise ValueError("this session was deleted")
        existing = self.find_by_harness_session(harness_session_id, harness_id)
        if existing:
            return self.public_session(existing)
        if self.service_transport(entry):
            info = opencode_service.info(entry, self.host_home_dir, harness_session_id)
            if not info.get("id"):
                raise ValueError("the harness service does not know this session")
            cwd = self.normalize_cwd(
                cwd or ((info.get("location") or {}).get("directory")) or self.host_home()
            )
            row = self._new_row(
                harness_id,
                harness_session_id,
                cwd,
                title or info.get("title") or "Imported session",
            )
            row["root_set"] = [cwd]
            row["model"] = model_value(info.get("model"))
            self._ensure_service_watch()
            try:
                rows, cursor = opencode_service.message_page(
                    entry,
                    self.host_home_dir,
                    harness_session_id,
                    limit=200,
                    order="desc",
                )
                rows.reverse()
                row["history_cursor"] = cursor or ""
                self._replay_service_messages(row["id"], rows)
            except Exception:
                with self.lock:
                    self.sessions.pop(row["id"], None)
                    self.events.pop(row["id"], None)
                    self.sequences.pop(row["id"], None)
                    if row.get("transcript"):
                        try:
                            os.remove(os.path.join(self.data_dir, row["transcript"]))
                        except OSError:
                            pass
                self._save_sessions()
                raise
            with self.lock:
                if self._service_waiting(row["id"]):
                    self.set_status(row["id"], "waiting")
                elif row["status"] == "idle":
                    times = info.get("time") or {}
                    self.set_status(row["id"], "working" if (times.get("busy") or 0) > (times.get("idle") or 0) else "idle")
            return self.public_session(row)
        cwd = self.normalize_cwd(cwd or self.host_home())
        connection = self.connection(harness_id)
        if not title:
            try:
                page = connection.list_sessions() or {}
                for session in page.get("sessions") or []:
                    if session.get("sessionId") == harness_session_id:
                        title = session.get("title") or title
                        break
            except (AcpError, ValueError):
                pass
        can_load = bool(connection.capabilities.get("loadSession"))
        can_resume = connection.session_capabilities().get("resume") is not None
        if not can_load and not can_resume:
            raise ValueError("this harness cannot reopen existing sessions")
        row = self._new_row(harness_id, harness_session_id, cwd, title or "Imported session")
        row["capabilities"] = connection.capabilities
        row["agent_info"] = connection.agent_info
        try:
            if can_load:
                result = connection.load_session(harness_session_id, cwd)
            else:
                result = connection.resume_session(harness_session_id, cwd)
        except AcpError as error:
            with self.lock:
                self.sessions.pop(row["id"], None)
                self.events.pop(row["id"], None)
                self.sequences.pop(row["id"], None)
                if row.get("transcript"):
                    try:
                        os.remove(os.path.join(self.data_dir, row["transcript"]))
                    except OSError:
                        pass
                self._save_sessions()
            raise ValueError(str(error)) from error
        row["root_set"] = connection.roots(harness_session_id) or [cwd]
        self._apply_session_state(row, result)
        self._emit(row["id"], {"type": "status", "status": row["status"]})
        self._save_sessions()
        return self.public_session(row)

    def discover(self, harness_id):
        """List sessions the harness already knows about (ACP session/list)."""
        entry = self.entry(harness_id)
        if not entry or entry.get("kind") != "acp" or not entry.get("enabled", True):
            return {"supported": False, "sessions": []}
        if self.service_transport(entry):
            try:
                rows = opencode_service.list_sessions(
                    entry, self.host_home_dir, limit=200
                )
            except Exception as error:  # noqa: BLE001 - discovery boundary
                return {"supported": False, "error": str(error), "sessions": []}
            output = []
            for session in rows:
                if not isinstance(session, dict):
                    continue
                session_id = str(session.get("id") or "")
                if not session_id:
                    continue
                if f"{harness_id}:{session_id}" in self.hidden_sessions:
                    continue
                times = session.get("time") or {}
                try:
                    busy = int(times.get("busy") or 0)
                    idle = int(times.get("idle") or 0)
                    updated = int(times.get("updated") or 0)
                except (TypeError, ValueError):
                    busy, idle, updated = 0, 0, 0
                active = busy > 0 and busy > idle
                output.append(
                    {
                        "harness": harness_id,
                        "session_id": session_id,
                        "cwd": str((session.get("location") or {}).get("directory") or ""),
                        "title": session.get("title") or "Untitled session",
                        "updated_at": opencode_service.iso_time(updated),
                        "discovered": True,
                        "status": "working" if active else "idle",
                        "native_active": active,
                        "native_updated": updated,
                    }
                )
            output.sort(key=lambda row: row.get("updated_at") or "", reverse=True)
            return {"supported": True, "sessions": output[:500]}
        try:
            connection = self.connection(harness_id)
            if connection.session_capabilities().get("list") is None:
                return {"supported": False, "sessions": []}
            rows = []
            cursor = None
            for _ in range(5):
                page = connection.list_sessions(cursor=cursor) or {}
                for session in page.get("sessions") or []:
                    session_id = session.get("sessionId")
                    cwd = session.get("cwd") or ""
                    # ACP requires a cwd to load a session. Hide history whose
                    # workspace no longer exists instead of offering a row that
                    # cannot open.
                    if not session_id or not cwd or not os.path.isdir(cwd):
                        continue
                    if f"{harness_id}:{session_id}" in self.hidden_sessions:
                        continue
                    rows.append({
                        "harness": harness_id,
                        "session_id": session_id,
                        "cwd": cwd,
                        "title": session.get("title") or "Untitled session",
                        "updated_at": session.get("updatedAt") or "",
                        "discovered": True,
                    })
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        except (AcpError, ValueError) as error:
            return {"supported": False, "error": str(error), "sessions": []}
        rows.sort(key=lambda row: row.get("updated_at") or "", reverse=True)
        for row in rows:
            row["native_active"] = False
            row["native_updated"] = 0
        return {"supported": True, "sessions": rows[:500]}

    def _new_row(self, harness_id, harness_session_id, cwd, title):
        row = {
            "id": local_id(harness_id),
            "harness": harness_id,
            "harness_session_id": harness_session_id or "",
            "cwd": cwd,
            "title": title or "New session",
            "status": "idle",
            "native": False,
            "created_at": now(),
            "updated_at": now(),
            "transcript": "",
            "last_seq": 0,
            "root_set": [cwd],
        }
        with self.lock:
            if harness_session_id and self.find_by_harness_session(harness_session_id, harness_id):
                raise ValueError("this conversation is already open")
            self.sessions[row["id"]] = row
            row["transcript"] = f"transcripts/{row['id']}.jsonl"
            self._save_sessions()
        return row

    def _apply_session_state(self, row, result):
        if not isinstance(result, dict):
            return
        if "configOptions" in result:
            row["config_options"] = result["configOptions"] or []
        if result.get("modes"):
            row["modes"] = result["modes"]
        if result.get("models"):
            row["models"] = result["models"]
        if result.get("currentModeId"):
            row["current_mode"] = result["currentModeId"]
        model = model_from_config_options(row.get("config_options"))
        if not model:
            model = model_from_models_state(row.get("models"))
        if model:
            row["model"] = model

    def native_activity(self, force=False):
        now = time.monotonic()
        if not force and now - self._activity_cache["at"] < 3:
            return self._activity_cache["value"]
        entry = next(
            (
                item
                for item in self.registry.get("harnesses", [])
                if (item.get("web") or {}).get("handoff") == "opencode"
                and item.get("enabled", True)
            ),
            None,
        )
        value = None
        if entry:
            web = entry.get("web") or {}
            value = opencode_activity({"base_url": web.get("url") or ""}, self.host_home_dir)
        available = isinstance(value, dict)
        self._activity_cache = {
            "at": now,
            "value": value if available else {},
            "available": available,
        }
        return self._activity_cache["value"]

    def native_activity_available(self):
        return bool(self._activity_cache.get("available"))

    def turns(self, session_id):
        with self.lock:
            self.get(session_id)
            if session_id not in self._turns:
                self._turns[session_id] = TurnQueue(self, session_id)
            return self._turns[session_id]

    def _complete_turn(self, session_id, success):
        turns = self._turns.get(session_id)
        if turns:
            turns.complete(success)

    def _user_message(self, session_id, text, message_id):
        turns = self._turns.get(session_id)
        pending = turns.sending if turns else None
        result = {
            "type": "message", "role": "user",
            "message_id": message_id or "user-" + uuid.uuid4().hex,
            "content": {"type": "text", "text": text},
        }
        if pending and pending["text"] == text:
            result["client_id"] = pending["id"]
            if pending["images"]:
                result["attachments"] = ["Image"] * len(pending["images"])
                if not text:
                    result["content"]["text"] = "Attached image"
        return result

    def features(self, row):
        entry = self.entry(row["harness"]) or {}
        managed = self.service_transport(entry)
        connection = self.connections.get(row["harness"])
        caps = connection.capabilities if connection else row.get("capabilities") or {}
        methods = caps.get("sessionCapabilities")
        if not isinstance(methods, dict):
            methods = {}
        prompt = caps.get("promptCapabilities")
        attached = (connection and not connection._closed.is_set()
                    and row["harness_session_id"] in connection.sessions)
        return {
            "managed": managed,
            "image": managed or (isinstance(prompt, dict) and prompt.get("image") is True),
            "steer": managed or bool(attached and getattr(connection, "steering", False)),
            "resume": managed or bool(caps.get("loadSession")) or methods.get("resume") is not None,
            "read_only": bool(row.get("archived") or not entry or not entry.get("enabled", True)
                              or (entry.get("kind") == "acp" and not managed and not attached
                                  and not caps.get("loadSession") and methods.get("resume") is None)),
        }

    def public_session(self, row, *, controls=True):
        native = {}
        entry = self.entry(row.get("harness"))
        web = (entry or {}).get("web") or {}
        if web.get("handoff") == "opencode" and entry.get("transport") != "acp" and row.get("harness_session_id"):
            hints = self._activity_cache["value"] if self.service_transport(entry) else self.native_activity()
            native = hints.get(row["harness_session_id"]) or {}
        native_active = bool(native.get("active"))
        try:
            native_updated = int(native.get("updated") or 0)
        except (TypeError, ValueError):
            native_updated = 0
        status = row.get("status") or "idle"
        if status == "detached":
            status = "idle"
        if native and not self.service_transport(entry):
            # The managed service is authoritative for live activity: it knows
            # about turns started by other clients and survives sidecar restarts
            # where the stored status is only a cache.
            if native_active:
                if status != "waiting":
                    status = "working"
            elif status in {"working", "starting"}:
                status = "idle"
        elif native_active and status == "idle":
            status = "working"
        result = {
            "id": row["id"],
            "harness": row["harness"],
            "harness_session_id": row.get("harness_session_id") or "",
            "cwd": row.get("cwd") or "",
            "title": row.get("title") or "",
            "status": status,
            "phase": row.get("phase") or "",
            "elapsed": self._elapsed(row["id"]),
            "native": bool(row.get("native")),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "last_seq": self.sequences.get(row["id"], 0),
            "config_options": row.get("config_options") or [],
            "modes": row.get("modes") or [],
            "models": row.get("models") or [],
            "model": row.get("model")
            or model_from_config_options(row.get("config_options"))
            or model_from_models_state(row.get("models"))
            or model_value(row.get("service_model")),
            "current_mode": row.get("current_mode") or "",
            "agent_info": row.get("agent_info") or {},
            "usage": row.get("usage") or None,
            "native_active": native_active,
            "native_updated": native_updated,
            "needs_sync": bool(row.get("service_needs_sync")),
            "has_history": bool(row.get("history_cursor")),
            "transcript": bool(row.get("transcript")),
            "features": self.features(row),
        }
        if controls:
            with self.lock:
                result["pending"] = [item["prompt_event"] for item in self.pending_permissions.values()
                                     if item["session_id"] == row["id"] and item.get("prompt_event")]
                turns = self._turns.get(row["id"])
                result["queue"] = turns.snapshot() if turns else {"revision": 0, "items": []}
        return result

    def list(self, harness_id=None, limit=50):
        try:
            limit = max(1, min(200, int(limit or 50)))
        except (TypeError, ValueError):
            limit = 50
        with self.lock:
            rows = [row.copy() for row in self.sessions.values() if not harness_id or row.get("harness") == harness_id]
        rows.sort(key=lambda row: row.get("updated_at") or "", reverse=True)
        return [self.public_session(row, controls=False) for row in rows[:limit]]

    def get(self, session_id):
        row = self.sessions.get(session_id)
        if not row:
            raise KeyError(session_id)
        return row

    def find_by_harness_session(self, harness_session_id, harness_id=None):
        if not harness_session_id:
            return None
        with self.lock:
            matches = [row for row in self.sessions.values()
                       if row.get("harness_session_id") == harness_session_id
                       and (harness_id is None or row.get("harness") == harness_id)]
            return matches[0] if len(matches) == 1 else None

    def refresh(self, session_id):
        """Reload a session's history from the harness and replace the transcript."""
        row = self.get(session_id)
        entry = self.entry(row["harness"])
        harness_session_id = row.get("harness_session_id") or ""
        if self.service_transport(entry):
            return self._refresh_service(row)
        if not entry or entry.get("kind") != "acp" or not harness_session_id:
            raise ValueError("this session cannot refresh its history")
        with self.lock:
            base = self._begin_refresh(row)
            old = row.copy()
        try:
            connection = self.connection(row["harness"])
            if not connection.capabilities.get("loadSession"):
                raise ValueError("this harness cannot replay session history")
            cwd = row.get("cwd") or self.host_home()
            additional = (row.get("root_set") or [])[1:]
            with self.lock:
                self._replays[session_id] = []
            result = connection.load_session(harness_session_id, cwd, additional)
            with self.lock:
                replay = self._replays.pop(session_id)
            state = row.copy()
            state["root_set"] = connection.roots(harness_session_id) or [cwd]
            state["agent_info"] = connection.agent_info
            self._apply_session_state(state, result)
            changes = {key: value for key, value in state.items() if row.get(key) != value}
            self._commit_refresh(row, base, replay, changes)
        except Exception:
            # ACP metadata notifications also write the row during session/load.
            with self.lock:
                if self.sessions.get(session_id) is row:
                    for key in ("title", "config_options", "model", "current_mode", "commands", "usage"):
                        if key in old:
                            row[key] = old[key]
                        else:
                            row.pop(key, None)
                    self._save_sessions()
            raise
        finally:
            with self.lock:
                self._replays.pop(session_id, None)
                self._refreshing.discard(session_id)
        return {"session": self.public_session(row), "events": len(replay) + 2}

    def _begin_refresh(self, row):
        session_id = row["id"]
        if self.get(session_id) is not row:
            raise ValueError("this session was replaced")
        if session_id in self._starting_turns or row.get("status") in {"starting", "working", "waiting"}:
            raise ValueError("this session is busy")
        if session_id in self._refreshing:
            raise ValueError("this session is already refreshing")
        self._refreshing.add(session_id)
        return self.sequences.get(session_id, 0)

    def _commit_refresh(self, row, base, replay, changes):
        """Prepare a complete replacement off-lock; publish only after success."""
        if not any(event["type"] in {"message", "tool_call", "plan"} for event in replay):
            raise ValueError("the harness did not replay session history")
        session_id = row["id"]
        name = row.get("transcript") or f"transcripts/{session_id}.jsonl"
        timestamp = now()
        events = [{"type": "reset"}, *replay, {"type": "status", "status": "idle"}]
        for seq, item in enumerate(events, base + 1):
            item.update(seq=seq)
            item.setdefault("at", timestamp)
        temporary = self.store.stage_transcript(name, events)
        try:
            with self.lock:
                service = self._service_buffers.get(session_id)
                if (self.get(session_id) is not row or self.sequences.get(session_id, 0) != base
                        or (service and service["epoch"] is not self._service_epochs.get(row["harness"]))
                        or row.get("status") in {"starting", "working", "waiting"}):
                    raise ValueError("session changed during refresh")
                previous = row.copy()
                row.update(changes)
                row.update(transcript=name, status="idle", last_seq=events[-1]["seq"], updated_at=timestamp)
                row.pop("service_needs_sync", None)
                try:
                    self._save_sessions()
                    os.replace(temporary, self.store.path(name))
                except Exception:
                    row.clear()
                    row.update(previous)
                    self._save_sessions()
                    raise
                self.events[session_id] = events[-EVENT_MEMORY_LIMIT:]
                self.sequences[session_id] = row["last_seq"]
                self._generations.pop(session_id, None)
                for subscriber in self.subscribers.get(session_id, []):
                    if subscriber.generation:
                        subscriber.put_nowait({"type": "resync"})
                    else:
                        for event in events:
                            subscriber.put_nowait(event)
                            if subscriber.invalid:
                                break
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)

    def _delete_native(self, harness_id, harness_session_id):
        if not harness_session_id:
            return False
        entry = self.entry(harness_id)
        if not entry:
            return False
        if self.service_transport(entry):
            try:
                return opencode_service.remove(entry, self.host_home_dir, harness_session_id)
            except Exception:
                return False
        if entry.get("kind") != "acp":
            return False
        try:
            connection = self.connections.get(harness_id) or self.connection(harness_id)
            return connection.delete_session(harness_session_id)
        except (AcpError, ValueError):
            return False

    def _remove_local(self, session_id):
        self._turn_started.pop(session_id, None)
        self._generations.pop(session_id, None)
        self._turns.pop(session_id, None)
        for key, pending in list(self.pending_permissions.items()):
            if pending["session_id"] == session_id:
                self.pending_permissions.pop(key, None)
                if pending.get("event"):
                    pending["event"].set()
        row = self.sessions.pop(session_id, None)
        self.events.pop(session_id, None)
        self.sequences.pop(session_id, None)
        self.subscribers.pop(session_id, None)
        if row and row.get("transcript"):
            try:
                os.remove(os.path.join(self.data_dir, row["transcript"]))
            except OSError:
                pass
        self._save_sessions()
        return row

    def delete(self, session_id, native=True):
        row = self.get(session_id)
        harness_session_id = row.get("harness_session_id") or ""
        native_deleted = self._delete_native(row["harness"], harness_session_id) if native else False
        if not native and harness_session_id:
            connection = self.connections.get(row["harness"])
            if connection:
                connection.forget_session(harness_session_id)
        if harness_session_id:
            # Hide even after a successful native delete so a cached
            # session/list cannot resurrect the conversation.
            self._hide_session(row["harness"], harness_session_id)
        with self.lock:
            self._remove_local(session_id)
        return {
            "deleted": session_id,
            "native_deleted": native_deleted,
        }

    def forget(self, harness_id, harness_session_id, native=True):
        existing = self.find_by_harness_session(harness_session_id, harness_id)
        if existing:
            return self.delete(existing["id"], native=native)
        native_deleted = self._delete_native(harness_id, harness_session_id) if native else False
        self._hide_session(harness_id, harness_session_id)
        return {
            "deleted": harness_session_id,
            "native_deleted": native_deleted,
        }

    def transcript(self, session_id, since=0, *, limit=None, before=""):
        if limit is None and not before:
            row = self.get(session_id)
            if not row.get("transcript"):
                return []
            rows = self.store.read_jsonl(row["transcript"])
            return [event for event in rows if int(event.get("seq") or 0) > int(since or 0)
                    or (not int(since or 0) and event.get("type") == "history")]
        # Pin both the file (a refresh may replace it) and the byte boundary
        # corresponding to last_seq. No parsing under the global manager lock.
        with self.lock:
            row = self.get(session_id)
            generation = self._generation(session_id)
            last = self.sequences.get(session_id, 0)
            handle = self.store.open_transcript(row.get("transcript"))
            size = handle.seek(0, os.SEEK_END)
        with handle:
            return transcript_log.page(handle, size, generation, last, limit or 80, before)

    # -- events ------------------------------------------------------------

    def _emit(self, session_id, event, broadcast=True):
        with self.lock:
            row = self.sessions.get(session_id)
            if not row:
                return
            kind = event.get("type")
            if kind == "queue":
                self._broadcast(session_id, event)
                return
            replay = self._replays.get(session_id)
            if replay is not None and kind not in transcript_log.LIVE_ONLY | {"error", "status", "permission_resolved"}:
                replay.append({"at": now(), **event})
                return
            if kind == "reset":
                self.events.pop(session_id, None)
                self._generations.pop(session_id, None)
            # History is a local cache insert, not a missing live event.
            sequence = self.sequences.get(session_id, 0) + int(broadcast)
            self.sequences[session_id] = sequence
            event = {"at": now(), **event, "seq": sequence}
            events = self.events.setdefault(session_id, [])
            events.append(event)
            if len(events) > EVENT_MEMORY_LIMIT:
                del events[: len(events) - EVENT_MEMORY_LIMIT]
            row["last_seq"] = sequence
            row["updated_at"] = event["at"]
            name = row.get("transcript") or f"transcripts/{session_id}.jsonl"
            path = self.store.path(name)
            try:
                if os.path.isfile(path) and os.path.getsize(path) >= TRANSCRIPT_MAX_BYTES:
                    # Keep writing the latest context even in very long sessions.
                    with open(path, "rb") as handle:
                        handle.seek(-TRANSCRIPT_MAX_BYTES // 2, os.SEEK_END)
                        handle.readline()
                        with open(path + ".tmp", "wb") as tail:
                            shutil.copyfileobj(handle, tail)
                    os.replace(path + ".tmp", path)
                    self._generations.pop(session_id, None)
                    self._broadcast(session_id, {"type": "resync"})
                self.store.append_jsonl(name, event)
                row["transcript"] = name
            except OSError as error:
                self.log(f"could not save transcript for {session_id}: {error}")
            if broadcast:
                self._broadcast(session_id, event)

    def _broadcast(self, session_id, event):
        # Called with self.lock held: queue order matches assigned sequence
        # even when several threads publish to the same session.
        for subscriber in self.subscribers.get(session_id, []):
            if event.get("type") == "reset" and subscriber.generation:
                subscriber.put_nowait({"type": "resync"})
            else:
                subscriber.put_nowait(event)

    def subscribe(self, session_id, since=None, generation=""):
        """Atomically cut the in-memory backlog over to a live subscription."""
        subscriber = transcript_log.Subscriber(generation)
        with self.lock:
            self.get(session_id)
            if since is not None:
                last = self.sequences.get(session_id, 0)
                epoch = self._generation(session_id)
                recent = self.events.get(session_id, [])
                backlog = []
                if (generation and generation != epoch) or since > last or since < 0:
                    backlog = [{"type": "resync"}]
                elif since < last:
                    backlog = [item for item in recent if item["seq"] > since and item["type"] != "history"]
                    if (len(backlog) != last - since or
                            (generation and any(item["type"] == "reset" for item in backlog))):
                        # Legacy sockets did not negotiate snapshot resync.
                        backlog = [{"type": "resync"}] if generation else None
            self.subscribers.setdefault(session_id, []).append(subscriber)
        if since is None:
            return subscriber
        if backlog is None:
            # The subscription covers all writes after `last`. Keep slow
            # legacy disk reads outside the manager lock.
            try:
                backlog = [item for item in self.transcript(session_id, since) if item["seq"] <= last]
            except Exception:
                self.unsubscribe(session_id, subscriber)
                raise
        return subscriber, backlog, epoch, last

    def unsubscribe(self, session_id, subscriber):
        with self.lock:
            values = self.subscribers.get(session_id, [])
            if subscriber in values:
                values.remove(subscriber)
            if not values:
                self.subscribers.pop(session_id, None)

    def _elapsed(self, session_id):
        started = self._turn_started.get(session_id)
        return int(time.monotonic() - started) if started is not None else None

    def set_status(self, session_id, status):
        row = self.sessions.get(session_id)
        if not row:
            return
        if status == "working" and row.get("status") not in {"working", "waiting"}:
            self._turn_started[session_id] = time.monotonic()
        elif status not in {"working", "waiting"}:
            self._turn_started.pop(session_id, None)
        row["status"] = status
        self._emit(session_id, {"type": "status", "status": status, "elapsed": self._elapsed(session_id)})
        self._save_sessions()

    def update(self, harness_session_id, update, connection=None):
        if connection is None:
            row = self.find_by_harness_session(harness_session_id)
            connection = self.connections.get(row["harness"]) if row else None
        if not connection or not isinstance(update, dict):
            return
        routes = connection.routes
        row = routes.row(harness_session_id)
        if not row:
            return
        kind = update.get("sessionUpdate") or ""
        session_id = row["id"]
        tags = routes.tags(harness_session_id)

        def emit(event):
            if session_id in self._reattaching and event and event["type"] in {
                "message", "tool_call", "notice", "subagent", "plan", "update"
            }:
                # A load-only agent rebuilds its state by replaying the same
                # history. Only an explicit refresh should replace our copy.
                return
            if event:
                self._emit(session_id, {**tags, **event})

        if kind == "subagent_update":
            emit(routes.announce(harness_session_id, update))
            return
        if kind in {"session_message", "session_message_chunk", "compaction_update", "compaction_summary_chunk"}:
            emit(routes.notice(harness_session_id, update))
            return
        if kind in {"notice", "session_notice"}:
            # A live notice is not part of the conversation or its replay.
            if routes.loading.get(routes.root(harness_session_id)) != "load":
                with self.lock:
                    self._broadcast(session_id, {"type": "notice", **tags, "update": {
                        "title": str(update.get("title") or "")[:500],
                        "message": str(update.get("description") or update.get("message") or "")[:20000],
                        "severity": update.get("severity"),
                    }})
            return
        if kind in {"agent_message_chunk", "agent_thought_chunk", "user_message_chunk"}:
            content = update.get("content") or {}
            role = {
                "agent_message_chunk": "agent",
                "agent_thought_chunk": "thought",
                "user_message_chunk": "user",
            }[kind]
            emit({"type": "message", "role": role, "message_id": update.get("messageId") or "",
                  "content": self._safe_content(content)})
            return
        if kind in {"tool_call", "tool_call_update"}:
            # A patch is sparse. In particular, [] replaces the previous array
            # while an absent (or null) field does not change it.
            event = {"type": "tool_call", "call_id": update.get("toolCallId") or ""}
            for field in ("title", "name", "kind", "status", "locations"):
                if update.get(field) is not None:
                    event[field] = update[field]
            for source, key in (("rawInput", "raw_input"), ("rawOutput", "raw_output")):
                if update.get(source) is not None:
                    event[key] = self._cap(update[source])
            if isinstance(update.get("content"), list):
                event["content"] = [self._safe_tool_content(item) for item in update["content"]]
            emit(event)
            return
        if kind in {"plan", "plan_update", "plan_removed"}:
            emit(routes.plan(harness_session_id, update))
            return
        if tags:
            # A child's configuration, usage and conversation title are
            # read-only context. They must never mutate the root's controls.
            if kind == "available_commands_update":
                return
            row = {}
        if kind == "config_option_update":
            row["config_options"] = update.get("configOptions") or []
            model = model_from_config_options(row["config_options"])
            model_changed = bool(model) and row.get("model") != model
            if model_changed:
                row["model"] = model
            emit({"type": "config", "config_options": row["config_options"],
                  "historical": routes.loading.get(routes.root(harness_session_id)) == "load"})
            if model_changed:
                emit({"type": "model", "model": model})
            if not tags:
                self._save_sessions()
            return
        if kind == "current_mode_update":
            row["current_mode"] = update.get("currentModeId") or ""
            emit({"type": "mode", "mode_id": row["current_mode"]})
            return
        if kind == "available_commands_update":
            commands = []
            for item in update.get("availableCommands") or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip().lstrip("/")
                if not name:
                    continue
                command = {"name": name, "description": str(item.get("description") or "")}
                if isinstance(item.get("input"), dict):
                    command["input"] = item["input"]
                commands.append(command)
            row["commands"] = commands
            self._emit(session_id, {"type": "commands", "commands": commands})
            self._save_sessions()
            return
        if kind == "session_info_update":
            if update.get("title") is not None:
                row["title"] = str(update["title"])[:200]
            if update.get("updatedAt"):
                row["updated_at"] = update["updatedAt"]
            emit({"type": "session_info", "title": row.get("title")})
            if not tags:
                self._save_sessions()
            return
        if kind == "usage_update":
            try:
                used = int(update.get("used") or 0)
                size = int(update.get("size") or 0)
            except (TypeError, ValueError):
                used, size = 0, 0
            usage = {
                "used": used,
                "size": size,
                "cost": update.get("cost") if isinstance(update.get("cost"), dict) else None,
                "at": now(),
            }
            if size > 0:
                row["usage"] = usage
            emit({"type": "usage", "usage": usage})
            if not tags:
                self._save_sessions()
            return
        if "usage" in kind.lower() or "cost" in kind.lower():
            emit({"type": "usage", "update": self._cap(update)})
            return
        emit({"type": "update", "session_update": kind, "update": self._cap(update)})

    def _cap(self, value, limit=20000):
        try:
            text = json.dumps(value)
        except (TypeError, ValueError):
            return value
        if len(text) <= limit:
            return value
        return {"truncated": True, "preview": text[:limit]}

    def _safe_content(self, content):
        if not isinstance(content, dict):
            return {"type": "text", "text": str(content)[:20000]}
        if content.get("type") == "image" and isinstance(content.get("data"), str):
            if len(content["data"]) > CONTENT_MAX_BYTES * 2:
                return {"type": "text", "text": "[image omitted: too large]"}
            return content
        if content.get("type") == "text":
            return {"type": "text", "text": str(content.get("text") or "")[:200000]}
        return self._cap(content)

    def _safe_tool_content(self, item):
        if not isinstance(item, dict):
            return {"type": "content", "content": {"type": "text", "text": str(item)[:4000]}}
        if item.get("type") == "diff":
            return {
                "type": "diff",
                "path": item.get("path"),
                "oldText": str(item["oldText"])[:200000] if item.get("oldText") is not None else None,
                "newText": str(item.get("newText") or "")[:200000],
            }
        if item.get("type") == "content":
            return {"type": "content", "content": self._safe_content(item.get("content") or {})}
        if item.get("type") == "terminal":
            return {"type": "terminal", "terminalId": item.get("terminalId")}
        if item.get("type") == "session":
            return {"type": "session", "sessionId": item.get("sessionId")}
        return self._cap(item, 8000)

    def detached(self, harness_session_id, reason, connection=None):
        with self.lock:
            harness = connection.entry["id"] if connection else None
            row = self.find_by_harness_session(harness_session_id, harness)
            if not row or (connection and self.connections.get(harness) is not connection):
                return
            if connection:
                connection.routes.cancel(harness_session_id, descendants=True)
                for sid, child in connection.routes.children.items():
                    state = child.get("state")
                    if (child["root"] == harness_session_id and isinstance(state, dict)
                            and state.get("state") in ("running", "requires_action")):
                        self._emit(row["id"], {"type": "subagent", **connection.routes.tags(sid), "status": "unknown"})
            row["status"] = "detached"
            self._turn_started.pop(row["id"], None)
            row["error"] = reason
            self._complete_turn(row["id"], False)
            self._emit(row["id"], {"type": "error", "error": reason})
            self._emit(row["id"], {"type": "status", "status": "detached", "features": self.features(row)})
            self._save_sessions()

    # -- shared harness service -------------------------------------------

    def _init_managed(self):
        self._service_epochs = {}
        self._service_controls = {}
        self._service_activity = {}
        self._service_children = {}
        self._service_lookups = {}
        self._service_synced = set()

    def _ensure_service_watch(self):
        if self.closing:
            return
        for entry in self.registry.get("harnesses", []):
            if not self.service_transport(entry) or not entry.get("enabled", True):
                continue
            with self._service_watch_lock:
                thread = self._service_threads.get(entry["id"])
                if thread and thread.is_alive():
                    # An adoption can join an already connected stream, after
                    # the original form.created/permission.asked was missed.
                    harness_id = entry["id"]
                    with self.lock:
                        epoch = self._service_epochs.get(harness_id)
                        if epoch is not None:
                            added = [r for r in self.sessions.values()
                                     if r["harness"] == harness_id and r["id"] not in self._service_synced]
                            self._service_synced.update(r["id"] for r in added)
                    if epoch is not None and added:
                        threading.Thread(
                            target=self._sync_service_requests, args=(entry, added, epoch), daemon=True,
                        ).start()
                    continue
                thread = threading.Thread(
                    target=self._service_event_loop,
                    args=(entry["id"],),
                    name=f"service-{entry['id']}",
                    daemon=True,
                )
                self._service_threads[entry["id"]] = thread
                thread.start()

    def _service_event_loop(self, harness_id):
        delay = 1.0
        while not self.closing:
            entry = self.entry(harness_id)
            if not self.service_transport(entry) or not entry.get("enabled", True):
                return
            try:
                for event in opencode_service.events(entry, self.host_home_dir):
                    if self.closing or self.entry(harness_id) != entry:
                        break
                    if event.get("type") == "server.connected":
                        with self.lock:
                            epoch = self._service_epochs[harness_id] = object()
                            self._service_ready.add(harness_id)
                        threading.Thread(
                            target=self._service_resync, args=(harness_id, epoch),
                            name=f"service-sync-{harness_id}", daemon=True,
                        ).start()
                        continue
                    delay = 1.0
                    try:
                        self.handle_service_event(harness_id, event)
                    except Exception as error:  # noqa: BLE001 - stream boundary
                        self.log(f"service event for {harness_id}: {type(error).__name__}")
            except Exception as error:  # noqa: BLE001 - reconnect boundary
                self.log(f"service stream for {harness_id}: {type(error).__name__}")
            finally:
                # A clean EOF loses events just like a socket error.
                self._service_disconnected(harness_id)
            if self.closing:
                return
            time.sleep(delay)
            delay = min(delay * 2, 15.0)

    def _service_disconnected(self, harness_id):
        with self.lock:
            self._service_ready.discard(harness_id)
            self._service_epochs.pop(harness_id, None)
            if self.closing:
                return
            for row in self.sessions.values():
                if row["harness"] != harness_id:
                    continue
                session_id = row["id"]
                self._service_synced.discard(session_id)
                if row.get("status") not in {"working", "waiting", "starting"}:
                    continue
                row["service_needs_sync"] = True
                if row.get("phase") != "reconnecting":
                    self._service_phase(row, "reconnecting")
                    self._emit(session_id, {"type": "notice", "update": {"title": "Reconnecting to the harness"}})
                    self._complete_turn(session_id, False)

    def _service_phase(self, row, phase):
        # Keep the queue's busy/waiting state while indicating a temporary stall.
        row["phase"] = phase
        self._emit(row["id"], {"type": "status", "status": row["status"], "phase": phase})

    def _mark_service_dirty(self, harness_id):
        changed = False
        with self.lock:
            for row in self.sessions.values():
                if row.get("harness") == harness_id:
                    row["service_needs_sync"] = True
                    changed = True
        if changed:
            self._save_sessions()

    def _schedule_service_refresh(self, row):
        if not row.get("service_needs_sync") or row["id"] in self._refreshing:
            return

        def run():
            time.sleep(0.5)
            if (self.closing or self.sessions.get(row["id"]) is not row or not row.get("service_needs_sync")
                    or row.get("status") in {"working", "waiting", "starting"}):
                return
            try:
                self._refresh_service(row)
            except Exception as error:  # noqa: BLE001 - background boundary
                self.log(f"service refresh for {row['id']}: {type(error).__name__}")

        threading.Thread(
            target=run,
            name=f"service-refresh-{row['id']}",
            daemon=True,
        ).start()

    def _service_resync(self, harness_id, epoch=None):
        entry = self.entry(harness_id)
        if not entry:
            return
        with self.lock:
            if self.closing or epoch is not self._service_epochs.get(harness_id):
                return
            local = [row for row in self.sessions.values() if row["harness"] == harness_id]
            self._service_synced.update(row["id"] for row in local)
            revisions = self._service_activity.copy()
        self._mark_service_dirty(harness_id)
        try:
            rows = opencode_service.list_sessions(entry, self.host_home_dir, limit=200)
        except Exception:
            rows = []
        index = {str(row.get("id")): row for row in rows if isinstance(row, dict)}
        with self.lock:
            if self.closing or epoch is not self._service_epochs.get(harness_id):
                return
            for info in index.values():
                if info.get("parentID"):
                    self._service_child(harness_id, "snapshot", info)
        local.sort(key=lambda row: (row.get("status") not in {"working", "waiting"},
                                    not self.subscribers.get(row["id"])))
        for row in local:
            session_id = row["id"]
            upstream = row.get("harness_session_id")
            if self.closing or epoch is not self._service_epochs.get(harness_id):
                return
            if not upstream:
                continue
            info = index.get(upstream, {})
            if not info and row.get("phase") == "reconnecting":
                try:
                    info = opencode_service.info(entry, self.host_home_dir, upstream)
                except Exception:
                    pass
            self._sync_service_requests(entry, [row], epoch)
            with self.lock:
                if (self.closing or epoch is not self._service_epochs.get(harness_id)
                        or self.sessions.get(session_id) is not row
                        or self._service_activity.get(session_id) != revisions.get(session_id)):
                    continue
                reference = self._service_model(info.get("model") or {})
                model = model_value(reference)
                if model:
                    row["service_model"] = reference
                    if row.get("model") != model:
                        row["model"] = model
                        self._emit(session_id, {"type": "model", "model": model})
                if not info:
                    continue
                times = info.get("time") or {}
                try:
                    busy = int(times.get("busy") or 0) > int(times.get("idle") or 0)
                except (TypeError, ValueError):
                    continue
                waiting = self._service_waiting(session_id)
                status = "waiting" if waiting else "working" if busy else "idle"
                if not busy and not waiting and info.get("outcome") == "failed":
                    status = "failed"
                if row.pop("phase", None) or row.get("status") != status:
                    self.set_status(session_id, status)
                if not busy and not waiting and self.subscribers.get(session_id):
                    self._schedule_service_refresh(row)
        self._save_sessions()

    def _sync_service_requests(self, entry, rows, epoch):
        # GET lists are independent: one unsupported endpoint must not hide
        # requests of the other kind. Never resurrect an answer that raced GET.
        for row in rows:
            session_id, upstream = row["id"], row.get("harness_session_id")
            for form in (False, True):
                for _ in range(3):
                    with self.lock:
                        if (self.closing or epoch is not self._service_epochs.get(row["harness"])
                                or self.sessions.get(session_id) is not row or not upstream):
                            return
                        revision = self._service_controls.get(session_id)
                        previous = {
                            key: item for key, item in self.pending_permissions.items()
                            if item.get("session_id") == session_id and item.get("native")
                            and bool(item.get("form")) == form
                        }
                    try:
                        pending = opencode_service.pending_requests(entry, self.host_home_dir, upstream, form)
                    except Exception:
                        break
                    with self.lock:
                        if (self.closing or epoch is not self._service_epochs.get(row["harness"])
                                or self.sessions.get(session_id) is not row):
                            return
                        if revision != self._service_controls.get(session_id):
                            continue
                        for item in pending:
                            key = item["id"]
                            if key not in previous:
                                self._service_permission(session_id, row, item, form)
                            previous.pop(key, None)
                        for key, old in previous.items():
                            if self.pending_permissions.get(key) is old:
                                self._service_resolved(row, key, form, "")
                        break

    def _service_claim(self, session_id, message_id):
        """Claim a message id so a local echo and the stream cannot duplicate it."""
        if not message_id:
            return True
        key = (session_id, message_id)
        with self.lock:
            if key in self._service_seen:
                return False
            self._service_seen[key] = time.monotonic()
            if len(self._service_seen) > 20000:
                for item in list(self._service_seen)[:2000]:
                    del self._service_seen[item]
        return True

    def handle_service_event(self, harness_id, event):
        kind = str(event.get("type") or "")
        data = event.get("data")
        if kind == "form.created" and isinstance(data, dict):
            data = data.get("form")
        if not kind.startswith(("session.", "permission.", "form.")) or not isinstance(data, dict):
            return
        harness_session_id = str(data.get("sessionID") or "")
        if not harness_session_id:
            return
        row = self.find_by_harness_session(harness_session_id, harness_id)
        if row:
            session_id = row["id"]
            if self._buffer_service_event(session_id, harness_id, event):
                return
        if kind in {"session.created", "session.deleted"} or kind.startswith("session.execution."):
            self._service_child(harness_id, kind, data)
        if not row:
            return

        if kind in {"permission.asked", "form.created"}:
            self._service_permission(session_id, row, data, kind == "form.created")
            return
        if kind in {"permission.replied", "form.replied", "form.cancelled"}:
            request_id = str(data.get("requestID") or data.get("id") or "")
            if kind == "permission.replied":
                decision = {"once": "allow_once", "always": "allow_always",
                            "reject": "reject_once"}.get(data.get("reply"), "")
            else:
                decision = "accept" if kind == "form.replied" else "cancel"
            self._service_resolved(row, request_id, kind.startswith("form."), decision)
            return

        if kind == "session.inbox.enqueued":
            item = data.get("item") or {}
            if not isinstance(item, dict) or item.get("type") not in {"user", "compaction"}:
                return
            payload = item.get("payload") or {}
            message_id = str(data.get("inboxID") or "")
            if self._service_claim(session_id, message_id):
                text = "/compact" if item["type"] == "compaction" else str(payload.get("text") or "")
                self._emit(session_id, self._user_message(session_id, text, message_id))
            return

        if kind in {"session.execution.succeeded", "session.execution.interrupted", "session.execution.failed"}:
            if event.get("id") and not self._service_claim(session_id, ("execution", event["id"])):
                return
            outcome = kind.rsplit(".", 1)[1]
            with self.lock:
                self._service_activity[session_id] = object()
                self._service_controls[session_id] = object()
                for key, pending in list(self.pending_permissions.items()):
                    if pending.get("session_id") == session_id and pending.get("native"):
                        self._service_resolved(row, key, bool(pending.get("form")), "cancel", terminal=True)
                for cache in (self._service_chunks, self._service_tool_inputs):
                    for key in list(cache):
                        if key[0] == session_id:
                            del cache[key]
                row.pop("phase", None)
                for result in self._service_outcome(outcome, data):
                    self._emit(session_id, result)
                self.set_status(session_id, "failed" if outcome == "failed" else "idle")
            self._complete_turn(session_id, outcome == "succeeded")
            self._schedule_service_refresh(row)
            return

        if kind in {"session.execution.started", "session.step.started"}:
            self._service_activity[session_id] = object()
            if isinstance(data.get("model"), dict):
                row["service_model"] = self._service_model(data["model"])
                model = model_value(row["service_model"])
                if model and row.get("model") != model:
                    row["model"] = model
                    self._emit(session_id, {"type": "model", "model": model})
                    self._save_sessions()
            if row.pop("phase", None) or row.get("status") not in {"working", "waiting"}:
                self.set_status(session_id, "waiting" if self._service_waiting(session_id) else "working")
            return
        if kind in {"session.retry.scheduled", "session.status"}:
            status = data.get("status") if kind == "session.status" else data
            if not isinstance(status, dict):
                return
            if kind == "session.status" and status.get("type") != "retry":
                if status.get("type") == "busy" and row.get("phase") == "retrying":
                    row.pop("phase")
                    self.set_status(session_id, row["status"])
                return
            self._service_activity[session_id] = object()
            if row.get("status") not in {"working", "waiting"}:
                self.set_status(session_id, "working")
            if row.get("phase") != "retrying" or kind == "session.retry.scheduled":
                self._service_phase(row, "retrying")
                self._emit(session_id, self._service_retry(status))
            return
        if kind in {"session.step.ended", "session.step.failed"}:
            files = self._service_files(data)
            if files:
                self._emit(session_id, files)
            self._service_usage(
                session_id,
                row,
                data.get("tokens"),
                data.get("model") or row.get("service_model"),
                data.get("cost"),
            )
            return

        if kind in {
            "session.text.started",
            "session.text.delta",
            "session.text.ended",
            "session.reasoning.started",
            "session.reasoning.delta",
            "session.reasoning.ended",
        }:
            self._service_text(session_id, kind, data, event.get("created"))
            return

        if kind in {"session.shell.started", "session.shell.ended"}:
            self._emit(session_id, self._service_shell(session_id, data["shell"], data.get("output")))
            return
        if kind in {
            "session.tool.input.started",
            "session.tool.called",
            "session.tool.progress",
            "session.tool.success",
            "session.tool.failed",
        }:
            self._service_tool(session_id, {**data, "created": event.get("created")}, kind.rsplit(".", 1)[-1])
            return

        if kind == "session.model.selected":
            value = data.get("model")
            if isinstance(value, dict):
                self._service_activity[session_id] = object()
                row["service_model"] = self._service_model(value)
                model = model_value(row["service_model"])
                changed = bool(model) and row.get("model") != model
                if changed:
                    row["model"] = model
                label = f"{value.get('providerID')}/{value.get('id')}"
                if value.get("variant"):
                    label += f"#{value['variant']}"
                self._emit(
                    session_id,
                    {"type": "notice", "update": {"title": f"Model: {label}"}},
                )
                if changed:
                    self._emit(session_id, {"type": "model", "model": model})
                self._save_sessions()
            return
        if kind == "session.agent.selected":
            agent = str(data.get("agent") or "")
            if agent:
                self._emit(
                    session_id,
                    {"type": "notice", "update": {"title": f"Agent: {agent}"}},
                )
            return

        if kind == "session.renamed":
            title = str(data.get("title") or "").strip()
            if title:
                row["title"] = title[:200]
                self._emit(session_id, {"type": "session_info", "title": row["title"]})
                self._save_sessions()
            return

        if kind in {"session.compaction.started", "session.compaction.ended", "session.compaction.failed"}:
            labels = {
                "session.compaction.started": "Compacting context",
                "session.compaction.ended": "Context compacted",
                "session.compaction.failed": "Compaction failed",
            }
            self._emit(session_id, {"type": "notice", "update": {"title": labels[kind]}})
            return

    @staticmethod
    def _service_model(model):
        return {k: model[k] for k in ("providerID", "id", "variant") if isinstance(model.get(k), str)}

    @staticmethod
    def _service_error(error):
        # A StructuredError also contains the raw provider response.
        if isinstance(error, dict):
            error = error.get("message")
        return error[:4000] if isinstance(error, str) else ""

    def _service_retry(self, data):
        update = {"title": "Retrying"}
        error = self._service_error(data.get("error") or data.get("message") or data.get("reason"))
        if error:
            update["message"] = error
        if isinstance(data.get("attempt"), int):
            update["attempt"] = data["attempt"]
            update["title"] += f" · attempt {data['attempt']}"
        at = data.get("at", data.get("next"))
        if isinstance(at, (int, float)):
            update["retry_at"] = at
        return {"type": "notice", "update": update}

    def _service_outcome(self, outcome, data):
        if outcome == "failed":
            error = self._service_error(data.get("error") or data.get("message"))
            yield {"type": "error", "error": error or "The harness turn failed"}
        yield {"type": "turn_end", "stop_reason": "end_turn" if outcome == "succeeded" else outcome}

    @staticmethod
    def _service_files(data):
        files = [item for item in data.get("files") or [] if isinstance(item, str)]
        if files:
            return {"type": "notice", "update": {
                "title": "Changed files", "message": ", ".join(files)[:2000], "files": files[:200],
            }}

    def _service_child(self, harness_id, kind, data):
        """Only relay a child's public activity to its parent, never its conversation."""
        child_id = data.get("sessionID") or data.get("id")
        key = (harness_id, child_id)
        if kind in {"session.created", "snapshot"}:
            if not child_id or not data.get("parentID"):
                return
            parent = self.find_by_harness_session(data["parentID"], harness_id)
            if not parent:
                return
            title = data.get("title") or data.get("agent") or "Subagent"
            self._service_children[key] = (parent["id"], title)
            if kind == "snapshot":
                return
        child = self._service_children.get(key)
        if not child:
            return
        status = {
            "session.created": "pending", "session.execution.started": "running",
            "session.execution.succeeded": "completed", "session.execution.failed": "failed",
            "session.execution.interrupted": "interrupted", "session.deleted": "deleted",
        }[kind]
        if kind == "session.deleted":
            del self._service_children[key]
        self._emit(child[0], {"type": "subagent", "child_id": child_id,
                              "update": {"title": child[1], "status": status}})

    @staticmethod
    def _service_timing(times):
        start = times.get("ran", times.get("started", times.get("created")))
        end = times.get("completed")
        if isinstance(start, (float, int)) and isinstance(end, (float, int)) and end >= start:
            return {"duration_ms": end - start}
        return {}

    def _service_text(self, session_id, kind, data, created):
        role = "agent" if kind.startswith("session.text.") else "thought"
        segment = "text" if role == "agent" else "reason"
        message = str(data.get("assistantMessageID") or "")
        ordinal = str(data.get("ordinal") or 0)
        key = (session_id, message, segment, ordinal)
        message_id = f"{message}:{segment}:{ordinal}"
        if kind.endswith(".started"):
            self._service_chunks[key] = {"created": created}
            return
        timing = {}
        streamed = False
        if kind.endswith(".delta"):
            text = str(data.get("delta") or "")
            if text:
                self._service_chunks.setdefault(key, {})["streamed"] = True
        else:
            text = str(data.get("text") or "")
            chunk = self._service_chunks.pop(key, {})
            timing = self._service_timing({**chunk, "completed": created})
            streamed = chunk.get("streamed")
            if streamed:
                text = ""
        if text or (timing and role == "thought" and streamed):
            self._emit(
                session_id,
                {
                    "type": "message",
                    "role": role,
                    "message_id": message_id,
                    "content": {"type": "text", "text": text},
                    **timing,
                },
            )

    def _service_tool(self, session_id, data, phase):
        event = self._service_tool_event(session_id, data, phase)
        if event:
            self._emit(session_id, event)

    def _service_tool_event(self, session_id, data, phase):
        state = data.get("state") if isinstance(data.get("state"), dict) else {}
        call_id = str(data.get("id") or "")
        key = (session_id, data.get("assistantMessageID"), call_id)
        # V2 supplies the name at input.started, the input at called, and
        # output at success/failed. Never let historical pages mutate a live call.
        stored = {} if phase in {"started", "replay"} else self._service_tool_inputs.get(key, {})
        name = str(data.get("name") or stored.get("name") or "")
        tool_input = self._service_input(data.get("input", state.get("input", stored.get("input"))))
        metadata = data.get("metadata") or state.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        title = metadata.get("title") or data.get("title") or stored.get("title")
        times = dict(data.get("time") or stored.get("time") or {})
        if phase != "replay" and call_id:
            if phase in {"failed", "success"}:
                self._service_tool_inputs.pop(key, None)
                times["completed"] = data.get("created")
            else:
                times.setdefault("created", data.get("created"))
                if phase == "called":
                    times["ran"] = data.get("created")
                self._service_tool_inputs[key] = {
                    "name": name, "input": tool_input, "time": times, "title": title,
                }
        status = state.get("status") if phase == "replay" else {
            "started": "streaming", "called": "running", "progress": "running",
            "success": "completed", "failed": "error",
        }.get(phase)
        tool_status = {
            "pending": "pending", "streaming": "streaming", "running": "in_progress",
            "in_progress": "in_progress", "completed": "completed", "error": "failed",
            "failed": "failed", "timeout": "failed", "killed": "failed",
        }.get(status, "unknown")
        error = self._service_error(data.get("error") or state.get("error") or metadata.get("error"))
        exit_code = metadata.get("exit", metadata.get("exitCode", metadata.get("exit_code")))
        if error or metadata.get("status") in ("failed", "error", "timeout", "killed"):
            tool_status = "failed"
        content = self._service_tool_content(data.get("content", state.get("content")))
        if not content and isinstance(metadata.get("output"), str):
            content = self._service_tool_content([{"type": "text", "text": metadata["output"]}])
        output = "\n".join(item["content"]["text"] for item in content
                           if item.get("type") == "content" and item["content"]["type"] == "text")
        if error and error not in output:
            content += self._service_tool_content([{"type": "text", "text": error}])
            output = (output + "\n" + error).strip()
        path = tool_input.get("filePath") or tool_input.get("file_path") or tool_input.get("path")
        paths = [path] if path else []
        kind = self._service_tool_kind(name)
        diffs = self._service_diffs(tool_input if kind == "edit" else {}, metadata, tool_status == "completed")
        for diff in diffs:
            if diff.get("path") and diff["path"] not in paths:
                paths.append(diff["path"])
        event = {
            "type": "tool_call",
            "call_id": call_id,
            "title": (title if isinstance(title, str) and title else self._service_tool_title(name, tool_input))[:2000],
            "name": name,
            "kind": kind,
            "status": tool_status,
            "content": diffs + content,
            "locations": [{"path": path} for path in paths],
            "raw_input": self._cap(tool_input),
            "raw_output": self._cap(output) if output else None,
            **self._service_timing(times),
        }
        if error:
            event["error"] = error
        if type(exit_code) is int:
            event["exit_code"] = exit_code
        if "duration_ms" not in event and type(metadata.get("durationMs")) is int:
            event["duration_ms"] = metadata["durationMs"]
        for field in ("additions", "deletions"):
            if type(metadata.get(field)) is int:
                event[field] = metadata[field]
            elif diffs and all(field in item for item in diffs):
                event[field] = sum(item[field] for item in diffs)
        return event

    @staticmethod
    def _service_input(value):
        if not isinstance(value, dict):
            return {}
        return {
            k: value[k][:200000] for k in (
                "command", "cmd", "cwd", "workdir", "description", "subagent_type", "agent",
                "filePath", "file_path", "path", "url", "query", "pattern", "include",
                "oldString", "old_string", "newString", "new_string", "content", "patchText",
            ) if isinstance(value.get(k), str)
        }

    def _service_diffs(self, tool_input, metadata, confirmed):
        path = tool_input.get("filePath") or tool_input.get("file_path") or tool_input.get("path") or ""
        files = metadata.get("files")
        if not isinstance(files, list) or not files:
            item = metadata.get("filediff") or metadata.get("fileDiff") or metadata.get("diff")
            files = [{"patch": item} if isinstance(item, str) else item]
        diffs = []
        for item in files[:50]:
            if not isinstance(item, dict):
                continue
            target = item.get("file") or item.get("filePath") or item.get("path") or item.get("relativePath") or path
            if not isinstance(target, str):
                continue
            old = item.get("before", item.get("oldText"))
            new = item.get("after", item.get("newText"))
            if isinstance(old, str) and isinstance(new, str):
                diff = {"type": "diff", "oldText": old[:200000], "newText": new[:200000]}
            elif isinstance(item.get("patch", item.get("diff")), str):
                patch = item.get("patch", item.get("diff"))
                diff = self._service_tool_content([{"type": "text", "text": patch}])[0]
            else:
                continue
            diff.update(path=target, proposed=not confirmed)
            for field in ("additions", "deletions"):
                if type(item.get(field)) is int:
                    diff[field] = item[field]
            diffs.append(diff)
        if diffs:
            return diffs
        old = tool_input.get("oldString", tool_input.get("old_string"))
        new = tool_input.get("newString", tool_input.get("new_string", tool_input.get("content")))
        if old is not None or new is not None:
            return [{"type": "diff", "path": path, "oldText": old or "", "newText": new or "",
                     "proposed": not confirmed}]
        if tool_input.get("patchText"):
            return self._service_tool_content([{"type": "text", "text": tool_input["patchText"]}])
        return []

    def _service_shell(self, session_id, shell, output):
        status = shell.get("status")
        code = shell.get("exit")
        if status == "exited":
            status = "error" if code else "completed"
        input_data = {"command": shell.get("command"), "cwd": shell.get("cwd")}
        event = self._service_tool_event(session_id, {
            "id": shell.get("shellID") or shell.get("id"), "name": "shell", "time": shell.get("time"),
            "input": input_data, "state": {"status": status}, "metadata": {"exit": code},
            "content": [{"type": "text", "text": output["output"]}] if output else [],
        }, "replay")
        if output and output.get("truncated"):
            event["truncated"] = True
        return event

    @staticmethod
    def _service_tool_kind(name):
        return {
            "shell": "execute",
            "bash": "execute",
            "edit": "edit",
            "write": "edit",
            "patch": "edit",
            "apply_patch": "edit",
            "multiedit": "edit",
            "read": "read",
            "list": "read",
            "glob": "search",
            "grep": "search",
            "webfetch": "fetch",
            "websearch": "fetch",
            "fetch": "fetch",
            "task": "other",
        }.get(name, "other")

    @staticmethod
    def _service_tool_title(name, tool_input):
        for key in ("command", "cmd"):
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for key in ("filePath", "file_path", "path", "pattern", "url", "query", "description", "subagent_type"):
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return f"{name} {value}"
        return name

    def _service_tool_content(self, rows):
        output = []
        for item in rows or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                output.append(
                    {
                        "type": "content",
                        "content": {"type": "text", "text": str(item.get("text") or "")[:200000]},
                    }
                )
                continue
            if item.get("type") == "file":
                mime = item.get("mime")
                uri = item.get("uri")
                prefix = f"data:{mime};base64,"
                if (mime in ("image/png", "image/jpeg", "image/gif", "image/webp")
                        and isinstance(uri, str) and uri.startswith(prefix)):
                    content = self._safe_content({"type": "image", "mimeType": mime, "data": uri[len(prefix):]})
                else:
                    content = {"type": "text", "text": str(item.get("name") or "File attachment")[:500]}
                output.append({"type": "content", "content": content})
            elif item.get("type") == "diff":
                output.append(self._safe_tool_content(item))
        return output

    def _service_usage(self, session_id, row, tokens, model, cost):
        if not isinstance(tokens, dict) or not isinstance(model, dict):
            return
        # One worker per harness. Coalesce newer steps while the model catalog
        # is cold; never put network I/O on the SSE reader or under self.lock.
        harness_id = row["harness"]
        with self.lock:
            running = harness_id in self._service_lookups
            pending = self._service_lookups.setdefault(harness_id, {})
            pending[session_id] = (row, tokens, model, cost)
            if running:
                return

        def run():
            while True:
                with self.lock:
                    if not pending:
                        del self._service_lookups[harness_id]
                        return
                    key = next(iter(pending))
                    current, counts, ref, amount = pending.pop(key)
                    previous = current.get("usage")
                try:
                    usage = self._service_usage_value(current, counts, ref, amount)
                except Exception:
                    continue
                with self.lock:
                    if (usage and not self.closing and self.sessions.get(key) is current and key not in pending
                            and current.get("usage") is previous and current.get("service_model", ref) == ref):
                        current["usage"] = usage
                        self._emit(key, {"type": "usage", "usage": usage})

        threading.Thread(target=run, name=f"service-usage-{harness_id}", daemon=True).start()

    def _service_usage_value(self, row, tokens, model, cost):
        if not isinstance(tokens, dict):
            return None
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}

        def number(value):
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        used = (
            number(tokens.get("input"))
            + number(tokens.get("output"))
            + number(tokens.get("reasoning"))
            + number(cache.get("read"))
            + number(cache.get("write"))
        )
        if used <= 0:
            return None
        entry = self.entry(row.get("harness"))
        try:
            size = opencode_service.model_context(entry, self.host_home_dir, model) if entry else 0
        except Exception:
            size = 0
        try:
            amount = float(cost or 0)
        except (TypeError, ValueError):
            amount = 0.0
        return {
            "used": used,
            "size": size or None,
            "cost": {"amount": amount, "currency": "USD"} if amount > 0 else None,
            "at": now(),
        }

    def _service_waiting(self, session_id):
        with self.lock:
            return any(p.get("session_id") == session_id for p in self.pending_permissions.values())

    def _service_resolved(self, row, request_id, form, decision, terminal=False):
        session_id = row["id"]
        with self.lock:
            self._service_controls[session_id] = object()
            pending = self.pending_permissions.get(request_id)
            if (not pending or not pending.get("native") or pending["session_id"] != session_id
                    or bool(pending.get("form")) != form):
                return
            del self.pending_permissions[request_id]
            self._emit(session_id, {
                "type": "permission_resolved", "request_id": request_id, "option_id": decision,
                "label": {"allow_once": "Allowed once", "allow_always": "Always allowed",
                          "reject_once": "Rejected", "accept": "Answered",
                          "cancel": "Cancelled"}.get(decision, "Request closed"),
            })
            if not terminal and row["status"] == "waiting" and not self._service_waiting(session_id):
                self.set_status(session_id, "working")

    def _reply_service_form(self, pending, decision):
        row = self.get(pending["session_id"])
        entry = self.entry(row["harness"])
        if not self.service_transport(entry) or row.get("harness_session_id") != pending["harness_session_id"]:
            raise ValueError("this session is no longer configured")
        answer = opencode_service.form_answer(pending["prompt_event"]["schema"], decision)
        return opencode_service.reply_form(
            entry, self.host_home_dir, pending["harness_session_id"], pending["request_id"], answer
        )

    def _service_permission(self, session_id, row, data, form=False):
        request_id = str(data.get("id") or "")
        if (not request_id or data.get("sessionID") != row.get("harness_session_id")
                or (data.get("state") or {}).get("status", "pending") != "pending"):
            return
        pending = {
            "session_id": session_id, "native": True, "request_id": request_id,
            "harness_session_id": row["harness_session_id"],
        }
        if form:
            pending["form"] = True
            prompt = {
                "type": "form_request", "request_id": request_id,
                "message": str(data.get("title") or "Question"),
                "schema": opencode_service.form_schema(data.get("fields") or []),
            }
        else:
            prompt = self._service_permission_event(request_id, data)
            pending["options"] = prompt["options"]
        pending["prompt_event"] = prompt
        with self.lock:
            self._service_controls[session_id] = object()
            if request_id in self.pending_permissions or self.sessions.get(session_id) is not row:
                return
            self.pending_permissions[request_id] = pending
            self._emit(session_id, prompt)
            if row.get("status") != "waiting":
                self.set_status(session_id, "waiting")

    def _service_permission_event(self, request_id, data):
        action = str(data.get("action") or "permission")
        resources = [str(item) for item in (data.get("resources") or []) if isinstance(item, str)]
        title = action
        if resources:
            title += " · " + ", ".join(resources[:3])
            if len(resources) > 3:
                title += f" +{len(resources) - 3}"
        options = [
            {"option_id": "allow_once", "name": "Allow once", "kind": "allow_once"},
            {"option_id": "allow_always", "name": "Always allow", "kind": "allow_always"},
            {"option_id": "reject_once", "name": "Reject", "kind": "reject_once"},
        ]
        source = data.get("source") or {}
        metadata = data.get("metadata") or {}
        raw = {"action": action, "resources": resources}
        if isinstance(data.get("save"), list):
            raw["save"] = [item for item in data["save"] if isinstance(item, str)]
        raw.update(self._service_input(metadata))
        content = self._service_diffs(raw, metadata, False)
        if isinstance(data.get("message"), str):
            content += self._service_tool_content([{"type": "text", "text": data["message"]}])
        return {
            "type": "permission_request", "request_id": request_id,
            "tool_call": {
                "call_id": str(source.get("id") or ""), "title": title[:2000],
                "kind": self._service_tool_kind(action), "content": content,
                "locations": [], "raw_input": self._cap(raw),
            },
            "options": options,
        }

    def _service_events(self, session_id, rows, include_turn_end=True, include_usage=True):
        events = []
        last_usage = None
        for message in rows or []:
            if not isinstance(message, dict):
                continue
            kind = message.get("type")
            message_id = str(message.get("id") or "")
            if kind == "shell":
                events.append(self._service_shell(session_id, message, message.get("output")))
                continue
            if kind in {"agent-switched", "model-switched"}:
                if kind == "agent-switched":
                    title = f"Agent: {message.get('agent') or ''}"
                else:
                    model = message.get("model") or {}
                    title = f"Model: {model.get('providerID')}/{model.get('id')}"
                    if model.get("variant"):
                        title += f"#{model['variant']}"
                events.append({"type": "notice", "update": {"title": title}})
                continue
            if kind == "compaction":
                if message.get("reason") != "auto":
                    self._service_claim(session_id, message_id)
                    events.append({"type": "message", "role": "user", "message_id": message_id,
                                   "content": {"type": "text", "text": "/compact"}})
                title = {"completed": "Context compacted", "failed": "Compaction failed",
                         "running": "Compacting context"}.get(message.get("status"))
                if title:
                    events.append({"type": "notice", "update": {"title": title}})
                continue
            if kind == "user":
                text = str(message.get("text") or ("Attached image" if message.get("files") else ""))
                if text:
                    self._service_claim(session_id, message_id)
                    events.append(
                        {
                            "type": "message",
                            "role": "user",
                            "message_id": message_id,
                            "content": {"type": "text", "text": text},
                        }
                    )
                continue
            if kind == "assistant":
                for index, part in enumerate(message.get("content") or []):
                    if not isinstance(part, dict):
                        continue
                    part_type = part.get("type")
                    if part_type == "reasoning":
                        events.append(
                            {
                                "type": "message",
                                "role": "thought",
                                "message_id": f"{message_id}:reason:{index}",
                                "content": {"type": "text", "text": str(part.get("text") or "")},
                                **self._service_timing(part.get("time") or {}),
                            }
                        )
                    elif part_type == "text":
                        events.append(
                            {
                                "type": "message",
                                "role": "agent",
                                "message_id": f"{message_id}:text:{index}",
                                "content": {"type": "text", "text": str(part.get("text") or "")},
                            }
                        )
                    elif part_type == "tool":
                        tool_event = self._service_tool_event(
                            session_id,
                            {**part, "id": part.get("id") or f"{message_id}:tool:{index}"},
                            "replay",
                        )
                        if tool_event:
                            events.append(tool_event)
                files = self._service_files(message.get("snapshot") or {})
                if files:
                    events.append(files)
                if isinstance(message.get("retry"), dict):
                    events.append(self._service_retry(message["retry"]))
                if message.get("tokens") and message.get("model"):
                    last_usage = message
                continue
            if kind == "idle" and include_turn_end:
                events.extend(self._service_outcome(message.get("outcome") or "end_turn", message))
        if include_usage and last_usage:
            row = self.sessions.get(session_id)
            if row:
                usage = self._service_usage_value(
                    row,
                    last_usage.get("tokens"),
                    last_usage.get("model"),
                    last_usage.get("cost"),
                )
                if usage:
                    row["usage"] = usage
                    events.append({"type": "usage", "usage": usage})
        return events

    def _replay_service_messages(self, session_id, rows):
        for event in self._service_events(session_id, rows):
            self._emit(session_id, event)

    def _buffer_service_event(self, session_id, harness_id, event):
        # Requests remain actionable during a slow fetch. Any resulting live
        # change invalidates the prepared replacement rather than being lost.
        if not event["type"].startswith("session."):
            return False
        with self.lock:
            buffer = self._service_buffers.get(session_id)
            if buffer is None or buffer["draining"] is threading.current_thread():
                kind = event["type"]
                if kind.startswith(("session.text.", "session.reasoning.")):
                    data = event["data"]
                    key = transcript_log.chunk_key(session_id, kind, data)
                    transcript_log.trim_snapshot(self._service_chunks.get(key, {}), kind, data)
                return False
            buffer["events"].append((harness_id, event))
            return True

    def _drain_service_events(self, session_id, replay):
        overlap = transcript_log.ServiceOverlap(replay)
        while True:
            with self.lock:
                buffer = self._service_buffers[session_id]
                batch = buffer["events"]
                if not batch or session_id not in self.sessions:
                    del self._service_buffers[session_id]
                    self._refreshing.discard(session_id)
                    return
                buffer["draining"] = threading.current_thread()
                buffer["events"] = []
            for harness_id, event in batch:
                try:
                    kind = event["type"]
                    if kind.startswith("session.tool.") and event["data"].get("id") in overlap.finished:
                        continue
                    text = kind.startswith(("session.text.", "session.reasoning."))
                    if text and not kind.endswith(".started"):
                        overlap.bind(event, session_id, self._service_chunks)
                    self.handle_service_event(harness_id, event)
                    if text and kind.endswith(".started"):
                        overlap.bind(event, session_id, self._service_chunks)
                except Exception as error:
                    self.log(f"buffered event for {harness_id}: {type(error).__name__}")
                    if session_id in self.sessions:
                        self.sessions[session_id]["service_needs_sync"] = True

    def _service_page_events(self, row, rows, older=False):
        # Normalization claims message IDs, caches tool inputs and updates
        # usage. A speculative page must not suppress a later live event.
        preview = copy.copy(self)
        preview.sessions = {row["id"]: row.copy()}
        preview._service_seen = {}
        preview._service_tool_inputs = {}
        return preview._service_events(row["id"], rows, include_turn_end=not older, include_usage=not older)

    def _refresh_service(self, row):
        session_id = row["id"]
        entry = self.entry(row["harness"])
        harness_session_id = row.get("harness_session_id") or ""
        if not entry or not harness_session_id:
            raise ValueError("this session cannot refresh its history")
        with self.lock:
            base = self._begin_refresh(row)
            self._service_buffers[session_id] = {
                "events": [], "draining": None, "epoch": self._service_epochs.get(row["harness"]),
            }
        committed = []
        try:
            rows, cursor = opencode_service.message_page(
                entry,
                self.host_home_dir,
                harness_session_id,
                limit=200,
                order="desc",
            )
            replay = self._service_page_events(row, list(reversed(rows)))
            changes = {"history_cursor": cursor or ""}
            for event in replay:
                if event["type"] == "usage" and event.get("usage"):
                    changes["usage"] = event["usage"]
            self._commit_refresh(row, base, replay, changes)
            committed = replay
            for event in replay:
                if event.get("role") == "user":
                    self._service_claim(session_id, event.get("message_id"))
        finally:
            self._drain_service_events(session_id, committed)
        return {"session": self.public_session(row), "events": len(committed) + 2}

    def history(self, session_id, cursor=""):
        row = self.get(session_id)
        entry = self.entry(row["harness"])
        if not self.service_transport(entry):
            raise ValueError("this session cannot page history")
        harness_session_id = row.get("harness_session_id") or ""
        with self.lock:
            original = row.get("history_cursor")
            cursor = (cursor or original or "").strip()
            if not cursor:
                return {"events": [], "has_more": False}
            if session_id in self._refreshing:
                raise ValueError("this session is refreshing")
            generation = self._generation(session_id)
        rows, next_cursor = opencode_service.message_page(
            entry,
            self.host_home_dir,
            harness_session_id,
            limit=200,
            cursor=cursor,
        )
        events = self._service_page_events(row, list(reversed(rows)), older=True)
        with self.lock:
            if (self.get(session_id) is not row or session_id in self._refreshing
                    or self._generation(session_id) != generation or row.get("history_cursor") != original):
                raise ValueError("session history changed while loading")
            row["history_cursor"] = next_cursor or ""
            if events:
                self._emit(
                    session_id,
                    {"type": "history", "events": events, "has_more": bool(next_cursor)},
                    broadcast=False,
                )
            self._save_sessions()
        return {"events": events, "has_more": bool(next_cursor)}

    def _prompt_service(self, row, entry, text, images, steer=False):
        harness_session_id = row.get("harness_session_id") or ""
        if not harness_session_id:
            raise ValueError("this session has no harness session id")
        session_id = row["id"]
        if steer:
            if row.get("status") != "working" or row.get("phase") == "reconnecting":
                raise ValueError("this turn cannot accept steering")
        elif row.get("status") in {"working", "waiting", "starting"}:
            raise ValueError("this session is busy; queue a follow-up")
        self._ensure_service_watch()
        if row.get("harness") not in self._service_ready:
            row["service_needs_sync"] = True
        delivery = "steer" if steer else "queue"
        revision = self._service_activity.get(session_id)
        reply = opencode_service.prompt(
            entry,
            self.host_home_dir,
            harness_session_id,
            text,
            images,
            delivery,
        )
        response = (reply or {}).get("data") or {}
        message_id = str(response.get("id") or "")
        if (not message_id or response.get("delivery", delivery) != delivery
                or response.get("sessionID", harness_session_id) != harness_session_id):
            row["service_needs_sync"] = True
            raise ValueError("the harness did not confirm the requested delivery")
        with self.lock:
            if self._service_claim(session_id, message_id):
                self._emit(session_id, self._user_message(session_id, text, message_id))
            # A fast turn may already have ended before the POST returns.
            if self._service_activity.get(session_id) is revision:
                self._service_activity[session_id] = object()
                if row.get("status") not in {"working", "waiting"}:
                    self.set_status(session_id, "working")
        self._save_sessions()
        return {"session": self.public_session(row)}

    # -- drivers -----------------------------------------------------------

    def connection(self, harness_id):
        with self.lock:
            gate = self._connection_locks.setdefault(harness_id, threading.Lock())
        with gate:
            with self.lock:
                entry = self.entry(harness_id)
                if not entry:
                    raise ValueError(f"unknown harness `{harness_id}`")
                if entry["kind"] != "acp" or self.service_transport(entry):
                    raise ValueError(f"harness `{harness_id}` is not a stdio ACP harness")
                if not entry.get("enabled", True):
                    raise ValueError(f"harness `{harness_id}` is disabled")
                previous = self.connections.get(harness_id)
                if previous and previous.alive() and previous.entry == entry:
                    return previous
            if previous:
                previous.close()
            connection = AcpConnection(entry, self, allow_fallback=self.allow_adapter_install())
            try:
                connection.initialize()
                with self.lock:
                    if self.entry(harness_id) != entry:
                        raise AcpError("harness configuration changed during initialization")
                    self.connections[harness_id] = connection
                return connection
            except Exception:
                connection.close()
                raise

    def _attach(self, row, connection):
        """Reconnect a local session to a fresh ACP process before prompting."""
        harness_session_id = row.get("harness_session_id")
        if self.connections.get(row["harness"]) is not connection:
            raise ValueError("this session is no longer connected")
        if harness_session_id in connection.routes.loading:
            raise ValueError("this session is still attaching")
        if not harness_session_id or harness_session_id in connection.sessions:
            return
        cwd = row.get("cwd") or self.host_home()
        additional = (row.get("root_set") or [])[1:]
        capabilities = connection.session_capabilities()
        try:
            if capabilities.get("resume") is not None:
                result = connection.resume_session(harness_session_id, cwd, additional)
            elif connection.capabilities.get("loadSession"):
                self._reattaching.add(row["id"])
                try:
                    result = connection.load_session(harness_session_id, cwd, additional)
                finally:
                    self._reattaching.discard(row["id"])
            else:
                raise ValueError("this harness cannot reopen existing sessions")
        except AcpError as error:
            raise ValueError(str(error)) from error
        with self.lock:
            if connection.routes.row(harness_session_id) is not row:
                raise ValueError("this session is no longer connected")
            row["root_set"] = connection.roots(harness_session_id)
            row["capabilities"] = connection.capabilities
            row["agent_info"] = connection.agent_info
            self._apply_session_state(row, result)
            if row.get("status") != "waiting":
                row["status"] = "idle"
            row.pop("error", None)
            self._save_sessions()

    def commands(self, session_id):
        row = self.get(session_id)
        entry = self.entry(row["harness"])
        if not entry:
            return {"commands": []}
        if entry.get("kind") == "exec":
            return {"commands": []}
        if self.service_transport(entry):
            directory = row.get("cwd") or ""
            commands = opencode_service.commands(entry, self.host_home_dir, directory)
            builtins = {"compact", "model", "agent"}
            commands = [
                item for item in commands if item.get("name") not in builtins
            ]
            return {
                "commands": [
                    {
                        "name": "compact",
                        "description": "Compact the conversation context",
                        "builtin": True,
                    },
                    {
                        "name": "model",
                        "description": "Switch the session model",
                        "options": opencode_service.models(
                            entry, self.host_home_dir, directory
                        ),
                        "builtin": True,
                    },
                    {
                        "name": "agent",
                        "description": "Switch the session agent",
                        "options": opencode_service.agents(
                            entry, self.host_home_dir, directory
                        ),
                        "builtin": True,
                    },
                    *commands,
                ]
            }
        commands = []
        for item in row.get("commands") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip().lstrip("/")
            if not name:
                continue
            command = {
                "name": name,
                "description": str(item.get("description") or ""),
            }
            if isinstance(item.get("input"), dict):
                command["input"] = item["input"]
            commands.append(command)
        return {"commands": commands}

    def command(self, session_id, name, text="", images=None):
        row = self.get(session_id)
        entry = self.entry(row["harness"])
        if not entry or not entry.get("enabled", True):
            raise ValueError(f"harness `{row['harness']}` is no longer configured")
        name = str(name or "").strip().lstrip("/")
        if not name or not re.fullmatch(r"[A-Za-z0-9_.:-]+", name):
            raise ValueError("invalid command name")
        text = (text or "").strip()
        images = images or []
        full_text = f"/{name}" + (f" {text}" if text else "")
        if entry.get("kind") == "exec":
            return self.prompt(session_id, full_text, images)
        if not self.service_transport(entry):
            return self.prompt(session_id, full_text, images)
        harness_session_id = row.get("harness_session_id") or ""
        if not harness_session_id:
            raise ValueError("this session has no harness session id")
        if name.lower() == "model":
            value = text.strip()
            if not value:
                raise ValueError("choose a model: /model provider/model")
            provider_id, _, model_id = value.partition("/")
            variant = None
            if "#" in model_id:
                model_id, variant = model_id.split("#", 1)
            if not provider_id or not model_id:
                raise ValueError("model must be provider/model")
            try:
                opencode_service.set_model(
                    entry,
                    self.host_home_dir,
                    harness_session_id,
                    provider_id,
                    model_id,
                    variant or None,
                )
            except Exception as error:  # noqa: BLE001 - HTTP boundary
                raise ValueError(str(error)) from error
            model = model_value(
                {"providerID": provider_id, "id": model_id, "variant": variant or ""}
            )
            if model and row.get("model") != model:
                row["model"] = model
                self._emit(session_id, {"type": "model", "model": model})
                self._save_sessions()
            return {"session": self.public_session(row)}
        if name.lower() == "agent":
            value = text.strip()
            if not value:
                raise ValueError("choose an agent: /agent name")
            try:
                opencode_service.set_agent(
                    entry, self.host_home_dir, harness_session_id, value
                )
            except Exception as error:  # noqa: BLE001 - HTTP boundary
                raise ValueError(str(error)) from error
            return {"session": self.public_session(row)}
        if name.lower() == "compact":
            reply = opencode_service.compact(entry, self.host_home_dir, harness_session_id)
            message_id = str(((reply or {}).get("data") or {}).get("id") or "")
            if self._service_claim(row["id"], message_id):
                self._emit(
                    row["id"],
                    {
                        "type": "message",
                        "role": "user",
                        "message_id": message_id or "user-" + uuid.uuid4().hex[:10],
                        "content": {"type": "text", "text": "/compact"},
                    },
                )
            return {"session": self.public_session(row)}
        known = {item.get("name") for item in self.commands(session_id)["commands"]}
        if name in known:
            try:
                opencode_service.command(
                    entry,
                    self.host_home_dir,
                    harness_session_id,
                    name,
                    text,
                    images,
                )
            except Exception as error:  # noqa: BLE001 - HTTP boundary
                raise ValueError(str(error)) from error
            return {"session": self.public_session(row)}
        return self._prompt_service(row, entry, full_text, images)

    def prompt(self, session_id, text=None, images=None, steer=False):
        if steer:
            return self._start_turn(session_id, text, images, True)
        with self.lock:
            live = {s["id"] for s in self.sessions.values() if s["status"] in {"working", "waiting", "starting"}}
            if session_id in self._starting_turns or session_id in live:
                raise ValueError("this session is busy; queue a follow-up")
            if len(live | self._starting_turns) >= self.max_sessions():
                raise ValueError("the concurrent session limit has been reached")
            self._starting_turns.add(session_id)
        try:
            return self._start_turn(session_id, text, images, False)
        finally:
            with self.lock:
                self._starting_turns.discard(session_id)

    def _start_turn(self, session_id, text, images, steer):
        row = self.get(session_id)
        entry = self.entry(row["harness"])
        if not entry or not entry.get("enabled", True):
            raise ValueError(f"harness `{row['harness']}` is no longer configured")
        text = (text or "").strip()
        images = images or []
        if not text and not images:
            raise ValueError("a prompt or image is required")
        blocks = []
        if text:
            blocks.append({"type": "text", "text": text})
        for image in images:
            if not isinstance(image, dict) or not image.get("data"):
                continue
            blocks.append(
                {
                    "type": "image",
                    "data": image["data"],
                    "mimeType": image.get("mimeType") or "image/png",
                }
            )
        if session_id in self._refreshing:
            raise ValueError("history is syncing; retry when it finishes")
        if not steer and row.get("status") in {"working", "starting", "waiting"}:
            raise ValueError("this session is busy; queue a follow-up")
        if entry["kind"] == "exec":
            self._emit(session_id, self._user_message(session_id, text, None))
            return self._run_exec(row, entry, text)
        if self.service_transport(entry):
            command = re.fullmatch(r"/([A-Za-z0-9_.:-]+)(?:\s+([\s\S]*))?", text)
            if command and not steer:
                result = self.command(session_id, command[1], command[2] or "", images)
                if command[1].lower() in {"model", "agent"}:
                    result["immediate"] = True
                return result
            return self._prompt_service(row, entry, text, images, steer=steer)
        connection = self.connection(row["harness"])
        if not row.get("harness_session_id"):
            raise ValueError("this session has no harness session id")
        self._attach(row, connection)
        row["root_set"] = connection.roots(row["harness_session_id"]) or row.get("root_set") or [row["cwd"]]
        upstream = row["harness_session_id"]
        if steer:
            connection.steer(upstream, blocks)
            self._emit(session_id, self._user_message(session_id, text, None))
            return {"session": self.public_session(row)}
        self._emit(session_id, self._user_message(session_id, text, None))
        self.set_status(session_id, "working")

        def run():
            failure = ""
            try:
                result = connection.prompt(upstream, blocks)
                reason = (result or {}).get("stopReason") or "end_turn"
            except Exception as error:  # noqa: BLE001 - background boundary
                reason = "failed"
                failure = str(error)
            with self.lock:
                if (self.connections.get(row["harness"]) is not connection or
                        row.get("harness_session_id") != upstream or row["status"] == "detached"):
                    return
                if reason == "failed":
                    self._emit(session_id, {"type": "error", "error": failure or "Prompt failed"})
                self._emit(session_id, {"type": "turn_end", "stop_reason": reason})
                self.set_status(session_id, "failed" if reason == "failed" else "idle")
                self._complete_turn(session_id, reason == "end_turn")

        threading.Thread(target=run, name=f"prompt-{session_id}", daemon=True).start()
        return {"session": self.public_session(row)}

    def _run_exec(self, row, entry, text):
        driver = ExecDriver(self, entry)
        self.exec_drivers[row["id"]] = driver
        self.set_status(row["id"], "working")

        def run():
            try:
                process = driver.start(text, row["cwd"])
                session_seen = row.get("harness_session_id") or ""
                for line in process.stdout:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    event = {"type": "message", "role": "agent", "content": {"type": "text", "text": line}}
                    if line.lstrip().startswith("{"):
                        try:
                            payload = json.loads(line)
                        except ValueError:
                            payload = None
                        if isinstance(payload, dict):
                            for key in PROMPT_SESSION_KEYS:
                                value = payload.get(key)
                                if isinstance(value, str) and value.strip() and not session_seen:
                                    session_seen = value.strip()
                                    row["harness_session_id"] = session_seen
                    self._emit(row["id"], event)
                code = process.wait()
                if not row.get("harness_session_id") and session_seen:
                    row["harness_session_id"] = session_seen
                self._emit(
                    row["id"],
                    {"type": "turn_end", "stop_reason": "end_turn" if code == 0 else f"exit {code}"},
                )
                self.set_status(row["id"], "idle" if code == 0 else "failed")
                self._save_sessions()
            except Exception as error:  # noqa: BLE001 - background boundary
                self._emit(row["id"], {"type": "error", "error": str(error)})
                self.set_status(row["id"], "failed")
            finally:
                if driver.process and driver.process.stdout:
                    driver.process.stdout.close()
                self.exec_drivers.pop(row["id"], None)
                self._complete_turn(row["id"], row.get("status") == "idle")

        threading.Thread(target=run, name=f"exec-{row['id']}", daemon=True).start()
        return {"session": self.public_session(row)}

    def cancel(self, session_id):
        row = self.get(session_id)
        self.turns(session_id).stopping = True
        driver = self.exec_drivers.get(session_id)
        if driver:
            driver.cancel()
            return {"cancelled": True}
        entry = self.entry(row["harness"])
        if self.service_transport(entry):
            session = row.get("harness_session_id") or ""
            if session:
                try:
                    opencode_service.interrupt(entry, self.host_home_dir, session)
                except Exception as error:  # noqa: BLE001 - HTTP boundary
                    raise ValueError(str(error)) from error
            return {"cancelled": True}
        connection = self.connections.get(row["harness"])
        if connection and row.get("harness_session_id"):
            connection.cancel(row["harness_session_id"])
            with self.lock:
                for pending in self.pending_permissions.values():
                    if pending.get("session_id") == session_id and not pending.get("native"):
                        pending["decision"] = None
                        pending["event"].set()
            return {"cancelled": True}
        return {"cancelled": False}

    def resume(self, session_id):
        row = self.get(session_id)
        entry = self.entry(row["harness"])
        if not entry or entry["kind"] != "acp" or not row.get("harness_session_id"):
            raise ValueError("this session cannot be resumed")
        if self.service_transport(entry):
            row.pop("error", None)
            if row.get("status") != "idle":
                self.set_status(session_id, "idle")
            return {"session": self.public_session(row)}
        connection = self.connection(row["harness"])
        attached = row["harness_session_id"] in connection.sessions
        if row.get("status") != "detached" and attached:
            return {"session": self.public_session(row)}
        self._attach(row, connection)
        row.pop("error", None)
        self.set_status(session_id, "idle")
        self._save_sessions()
        return {"session": self.public_session(row)}

    def mode(self, session_id, mode_id):
        row = self.get(session_id)
        modes = row.get("modes") or {}
        if not isinstance(modes, dict) or not any(
            option.get("id") == mode_id for option in modes.get("availableModes") or []
        ):
            raise ValueError("unknown session mode")
        connection = self.connection(row["harness"])
        self._attach(row, connection)
        connection.set_mode(row["harness_session_id"], mode_id)
        row["current_mode"] = mode_id
        self._emit(session_id, {"type": "mode", "mode_id": mode_id})
        self._save_sessions()
        return {"session": self.public_session(row)}

    def config(self, session_id, config_id, value, boolean=False):
        row = self.get(session_id)
        if self.service_transport(self.entry(row["harness"])):
            return {
                "config_options": row.get("config_options") or [],
                "session": self.public_session(row),
            }
        if not row.get("harness_session_id"):
            raise ValueError("this session is not connected")
        connection = self.connection(row["harness"])
        self._attach(row, connection)
        result = connection.set_config(row["harness_session_id"], config_id, value, boolean)
        if isinstance(result, dict) and isinstance(result.get("configOptions"), list):
            row["config_options"] = result["configOptions"]
            model = model_from_config_options(result["configOptions"])
            model_changed = bool(model) and row.get("model") != model
            if model_changed:
                row["model"] = model
            self._emit(session_id, {"type": "config", "config_options": result["configOptions"]})
            if model_changed:
                self._emit(session_id, {"type": "model", "model": model})
            self._save_sessions()
        return {
            "config_options": row.get("config_options") or [],
            "session": self.public_session(row),
        }

    # -- ACP host ----------------------------------------------------------

    def host_home(self):
        return self.host_home_dir

    def log(self, line):
        try:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(f"{now()} {line}\n")
        except OSError:
            pass

    def roots_for(self, session_id, connection=None, grant=None):
        with self.lock:
            if connection is None:
                row = self.find_by_harness_session(session_id)
                connection = self.connections.get(row["harness"]) if row else None
            if not connection or not connection.routes.row(session_id):
                return []
            entry = self.entry(connection.entry["id"])
            if not entry or not entry.get("enabled", True) or entry != connection.entry:
                return []
            if grant and not entry.get(grant):
                return []
            return connection.roots(session_id)

    def permission(self, harness_session_id, tool_call, options, connection=None, *, form=None, event=None):
        request_id = "perm_" + uuid.uuid4().hex[:12]
        if form:
            prompt = {
                "type": "form_request", "message": form["message"], "schema": form["requestedSchema"],
                "call_id": form.get("toolCallId") or "",
            }
        else:
            options = [item for item in options if isinstance(item, dict) and isinstance(item.get("optionId"), str)]
            prompt = {
                "type": "permission_request",
                "tool_call": {
                    "call_id": tool_call.get("toolCallId") or "",
                    "title": tool_call.get("title"),
                    "kind": tool_call.get("kind"),
                    "content": [self._safe_tool_content(item) for item in tool_call.get("content") or []],
                    "locations": tool_call.get("locations") or [],
                    "raw_input": self._cap(tool_call.get("rawInput")),
                },
                "options": [
                    {
                        "option_id": option.get("optionId"),
                        "name": option.get("name"),
                        "kind": option.get("kind"),
                    }
                    for option in options
                ],
            }
        cancelled = {"action": "cancel"} if form else {"outcome": "cancelled"}
        with self.lock:
            if connection is None:
                row = self.find_by_harness_session(harness_session_id)
                connection = self.connections.get(row["harness"]) if row else None
            row = connection.routes.row(harness_session_id) if connection else None
            if not row or (event and event.is_set()):
                return cancelled
            if event is None:
                event = threading.Event()
                connection.routes.interactions[event] = (harness_session_id, event)
            tags = connection.routes.tags(harness_session_id)
            prompt.update(request_id=request_id, **tags)
            session_id = row["id"]
            previous = next((p.get("previous") for p in self.pending_permissions.values()
                             if p["session_id"] == session_id), row.get("status"))
            pending = {
                "session_id": session_id, "event": event, "decision": None,
                "options": options, "form": bool(form), "prompt_event": prompt,
                "previous": previous, "harness_session_id": harness_session_id,
            }
            self.pending_permissions[request_id] = pending
            self._emit(session_id, prompt)
            if row.get("status") != "waiting":
                self.set_status(session_id, "waiting")
        answered = event.wait(60 * 60)
        with self.lock:
            connection.routes.interactions.pop(event, None)
            self.pending_permissions.pop(request_id, None)
            current = connection.routes.row(harness_session_id) is row
            decision = pending.get("decision") if answered and current else None
            result = cancelled
            option_id, label = None, "Cancelled"
            if form:
                try:
                    result = validate_form_response(prompt["schema"], decision or cancelled)
                except ValueError:
                    result = cancelled
                option_id = result["action"]
                label = {"accept": "Answered", "decline": "Declined", "cancel": "Cancelled"}[option_id]
            else:
                selected = next((o for o in options if o["optionId"] == decision), None)
                if selected:
                    option_id, label = decision, str(selected.get("name") or decision)
                    result = {"outcome": "selected", "optionId": option_id}
            self._emit(session_id, {
                "type": "permission_resolved", "request_id": request_id,
                "option_id": option_id, "label": label, **tags,
            })
            if current and row.get("status") == "waiting" and not any(
                p["session_id"] == session_id for p in self.pending_permissions.values()
            ):
                self.set_status(session_id, "idle" if previous == "idle" else "working")
            return result

    def resolve_permission(self, request_id, option_id, session_id=None):
        with self.lock:
            pending = self.pending_permissions.get(request_id)
            if not pending or (session_id is not None and pending["session_id"] != session_id):
                raise KeyError(request_id)
            if pending.get("responding"):
                raise ValueError("this request is already being answered")
            if pending.get("form"):
                if not isinstance(option_id, dict) or option_id.get("action") not in {"accept", "cancel", "decline"}:
                    raise ValueError("invalid form decision")
                if option_id["action"] == "accept" and not isinstance(option_id.get("content"), dict):
                    raise ValueError("missing form response")
                if not pending.get("native"):
                    option_id = validate_form_response(pending["prompt_event"]["schema"], option_id)
            elif option_id is not None:
                choices = [item.get("optionId") or item.get("option_id") for item in pending.get("options") or []]
                if not isinstance(option_id, str) or option_id not in choices:
                    raise ValueError("unknown permission option")
            pending["responding"] = True
        try:
            return self._answer_request(request_id, pending, option_id)
        except Exception:
            pending.pop("responding", None)
            raise

    def _answer_request(self, request_id, pending, option_id):
        if pending.get("native"):
            row = self.sessions.get(pending.get("session_id"))
            entry = self.entry(row["harness"]) if row else None
            if not entry:
                raise ValueError("this session is no longer configured")
            mapping = {
                "allow_once": "once",
                "allow_always": "always",
                "reject_once": "reject",
                "once": "once",
                "always": "always",
                "reject": "reject",
            }
            reply = mapping.get(str(option_id))
            if pending.get("form"):
                self._reply_service_form(pending, option_id)
                label = {"accept": "Answered", "decline": "Declined", "cancel": "Cancelled"}[option_id["action"]]
                option_id = option_id["action"]
            elif reply:
                opencode_service.reply_permission(
                    entry,
                    self.host_home_dir,
                    pending.get("harness_session_id") or "",
                    request_id,
                    reply,
                )
                label = {"once": "Allowed once", "always": "Always allowed", "reject": "Rejected"}[reply]
            else:
                raise ValueError("unknown permission option")
            with self.lock:
                if not self.pending_permissions.pop(request_id, None):
                    return {"request_id": request_id}
                more = any(item["session_id"] == pending["session_id"] for item in self.pending_permissions.values())
            self._emit(
                pending["session_id"],
                {
                    "type": "permission_resolved",
                    "request_id": request_id,
                    "option_id": option_id,
                    "label": label,
                },
            )
            if not more and row and row.get("status") == "waiting":
                self.set_status(pending["session_id"], "working")
            return {"request_id": request_id}
        pending["decision"] = option_id
        pending["event"].set()
        return {"request_id": request_id}

    def read_text(self, path, line=None, limit=None, *, session_id=None, connection=None):
        roots = self._roots_for_path_lookup(path, session_id, connection)
        path = os.path.realpath(path)
        if not any(_within(root, path) for root in roots):
            raise AcpError("file is outside the session workspace")
        if ((line is not None and (type(line) is not int or line < 1)) or
                (limit is not None and (type(limit) is not int or limit < 0))):
            raise AcpError("invalid line or limit", -32602)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                if line is None and limit is None:
                    text = handle.read()
                else:
                    rows = []
                    for number, value in enumerate(handle, 1):
                        if limit is not None and len(rows) >= limit:
                            break
                        if number >= (line or 1):
                            rows.append(value)
                    text = "".join(rows)
        except OSError as error:
            raise AcpError(f"could not read {path}: {error}") from error
        self.audit("fs.read", path)
        return text

    def write_text(self, path, content, *, session_id=None, connection=None):
        if not isinstance(content, str):
            raise AcpError("file content is required", -32602)
        roots = self._roots_for_path_lookup(path, session_id, connection)
        path = os.path.realpath(path)
        if not any(_within(root, path) for root in roots):
            raise AcpError("file is outside the session workspace")
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
        except OSError as error:
            raise AcpError(f"could not write {path}: {error}") from error
        self.audit("fs.write", path, f"{len(content.encode('utf-8'))} bytes")

    def _roots_for_path_lookup(self, path, session_id=None, connection=None):
        # Only legacy, direct host calls may omit identity. Never infer the
        # requesting session from the path, even when roots do not overlap.
        if session_id is None and connection is None:
            with self.lock:
                live = [(conn, sid) for conn in self.connections.values() for sid in conn.sessions
                        if conn.routes.row(sid)]
                if len(live) == 1:
                    connection, session_id = live[0]
        roots = self.roots_for(session_id, connection, "delegate_fs")
        if not roots:
            raise AcpError("unknown session or filesystem delegation disabled")
        if not isinstance(path, str) or not os.path.isabs(path):
            raise AcpError("file path must be absolute", -32602)
        return roots

    def create_terminal(self, harness_session_id, command, args, env_pairs, cwd, output_limit, connection=None):
        if connection is None:
            row = self.find_by_harness_session(harness_session_id)
            connection = self.connections.get(row["harness"]) if row else None
        roots = self.roots_for(harness_session_id, connection, "delegate_terminal")
        if not roots:
            raise AcpError("terminal delegation is disabled for this harness")
        if cwd is not None and (not isinstance(cwd, str) or not os.path.isabs(cwd)):
            raise AcpError("terminal cwd must be absolute", -32602)
        cwd = os.path.realpath(cwd or roots[0])
        if not any(_within(root, cwd) for root in roots):
            raise AcpError("terminal cwd is outside the session workspace")
        if not command:
            raise AcpError("terminal command is required")
        binary = command if os.path.isabs(command) else shutil.which(command)
        if not binary:
            raise AcpError(f"`{command}` was not found on PATH")
        env = sanitized_env(self.host_home_dir)
        for item in env_pairs or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name or "=" in name or name.upper().startswith("ORQELLA_"):
                continue
            env[name] = str(item.get("value") or "")
        terminal = Terminal(binary, [str(arg) for arg in args or []], cwd, env, output_limit)
        terminal.session_id = harness_session_id
        terminal.connection = connection
        terminal.root_session_id = connection.routes.root(harness_session_id)
        self.audit("terminal", cwd, command + " " + " ".join(str(arg) for arg in args or []))
        with self.lock:
            if self.roots_for(harness_session_id, connection, "delegate_terminal") == roots:
                self.terminals[terminal.id] = connection.terminals[terminal.id] = terminal
                return terminal
        terminal.release()
        raise AcpError("session changed during terminal creation")

    def terminal_output(self, terminal_id, session_id=None):
        with self.lock:
            terminal = self.terminals.get(terminal_id)
            if not terminal:
                raise KeyError(terminal_id)
            row = terminal.connection.routes.row(terminal.session_id)
            if not row or (session_id is not None and row["id"] != session_id):
                raise KeyError(terminal_id)
        return terminal.output()

    def close_terminals(self, harness_session_id, connection=None, terminal_id=None):
        with self.lock:
            if connection is None:
                row = self.find_by_harness_session(harness_session_id)
                connection = self.connections.get(row["harness"]) if row else None
            if not connection:
                return
            closing = [t for t in connection.terminals.values()
                       if harness_session_id in (None, t.session_id, t.root_session_id)
                       and (terminal_id is None or t.id == terminal_id)]
            for terminal in closing:
                self.terminals.pop(terminal.id, None)
                connection.terminals.pop(terminal.id, None)
        for terminal in closing:
            terminal.release()

    def normalize_cwd(self, cwd):
        value = str(cwd or "").strip()
        if not value:
            value = self.host_home_dir
        value = os.path.abspath(os.path.expanduser(value))
        if not os.path.isdir(value):
            raise ValueError(f"`{value}` is not a directory")
        return value

    def audit(self, action, path, detail=""):
        try:
            self.store.append_jsonl(
                "audit.jsonl",
                {"at": now(), "action": action, "path": path, "detail": detail[:400]},
            )
        except OSError:
            pass

    def close(self):
        self.closing = True
        try:
            self.embedded.close_all()
        except Exception:  # noqa: BLE001 - shutdown boundary
            pass
        for connection in list(self.connections.values()):
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - shutdown boundary
                pass
        self.connections.clear()
