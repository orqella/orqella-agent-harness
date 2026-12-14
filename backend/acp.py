"""Agent Client Protocol client (ACP v1, JSON-RPC 2.0 over stdio).

The module is the client: it spawns the harness, multiplexes sessions, streams
normalized updates to the UI, and mediates filesystem and terminal requests.
"""
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from functools import cached_property

from acp_features import Routes, validate_schema

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 8 * 1024 * 1024
DEFAULT_OUTPUT_LIMIT = 1024 * 1024
MAX_OUTPUT_LIMIT = 4 * 1024 * 1024
TERMINAL_TIMEOUT_SECONDS = 30 * 60


class AcpError(RuntimeError):
    def __init__(self, message, code=None, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


class AcpUnavailable(AcpError):
    """The agent binary or adapter could not be started."""


class AcpProtocolError(AcpError):
    """The agent returned malformed or unexpected protocol data."""


def _within(root, path):
    """Compare against a canonical, pinned workspace root from session setup."""
    try:
        return os.path.commonpath([root, os.path.realpath(path)]) == root
    except (OSError, ValueError):
        return False


def strip_control(text):
    """Remove terminal control sequences for display-safe event payloads."""
    import re

    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return "".join(
        character
        for character in text
        if character in "\n\t\r" or ord(character) >= 32
    )


class Terminal:
    def __init__(self, command, args, cwd, env, output_limit):
        self.id = "term_" + uuid.uuid4().hex[:16]
        self.command = command
        self.args = args
        self.cwd = cwd
        self.output_limit = max(0, min(int(output_limit if output_limit is not None else DEFAULT_OUTPUT_LIMIT), MAX_OUTPUT_LIMIT))
        self.buffer = b""
        self.truncated = False
        self.exit_status = None
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.process = subprocess.Popen(
            [command, *args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.reader = threading.Thread(target=self._read, name=f"acp-terminal-{self.id}", daemon=True)
        self.reader.start()

    def _read(self):
        try:
            while True:
                chunk = self.process.stdout.read1(4096)
                if not chunk:
                    break
                with self.lock:
                    self.buffer += chunk
                    if len(self.buffer) > self.output_limit:
                        overflow = len(self.buffer) - self.output_limit
                        self.buffer = self.buffer[overflow:]
                        # Trim a split leading UTF-8 continuation, preserving
                        # the partial final character for the next read.
                        offset = 0
                        while offset < len(self.buffer) and self.buffer[offset] & 0xC0 == 0x80:
                            offset += 1
                        self.buffer = self.buffer[offset:]
                        self.truncated = True
        except (OSError, ValueError):
            pass
        finally:
            code = self.process.wait()
            with self.lock:
                self.exit_status = {
                    "exitCode": code,
                    "signal": signal.Signals(-code).name if code is not None and code < 0 else None,
                }
            self.done.set()

    def output(self):
        with self.lock:
            return {
                "output": self.buffer.decode("utf-8", errors="replace"),
                "truncated": self.truncated,
                **({"exitStatus": self.exit_status} if self.exit_status else {}),
            }

    def kill(self):
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                try:
                    self.process.terminate()
                except OSError:
                    pass
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except (OSError, ProcessLookupError):
                    pass

    def release(self):
        self.kill()
        try:
            self.process.stdout.close()
        except (OSError, ValueError):
            pass


class AcpConnection:
    """One agent process with multiplexed ACP sessions."""

    def __init__(self, entry, host, allow_fallback=False):
        self.entry = entry
        self.host = host
        self.allow_fallback = allow_fallback
        self.process = None
        self.stdin = None
        self.stdout = None
        self.capabilities = {}
        self.agent_info = {}
        self.steering = False
        self.sessions = {}
        self.terminals = {}
        self._next_id = 0
        self._pending = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = threading.Event()
        self._stderr_tail = ""
        self.last_error = ""
        self.started_at = 0.0

    @cached_property
    def routes(self):
        return Routes(self)

    # -- process lifecycle -------------------------------------------------

    def start(self):
        if self._closed.is_set():
            raise AcpError("a closed connection cannot be reused")
        if self.process and self.process.poll() is None:
            return
        from registry import resolve_command

        command, args, source = resolve_command(self.entry, allow_fallback=self.allow_fallback)
        if not command:
            raise AcpUnavailable(source or f"`{self.entry.get('command')}` is not installed")
        env = sanitized_env(self.host.host_home())
        for key, value in (self.entry.get("env") or {}).items():
            resolved = resolve_env_value(value)
            if resolved is not None and not key.upper().startswith("ORQELLA_"):
                env[key] = resolved
        try:
            self.process = subprocess.Popen(
                [command, *args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=self.host.host_home(),
                env=env,
            )
        except OSError as error:
            raise AcpUnavailable(f"could not start `{command}`: {error}") from error
        self.stdin = self.process.stdin
        self.stdout = self.process.stdout
        self.started_at = time.monotonic()
        threading.Thread(target=self._read_stdout, name="acp-stdout", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="acp-stderr", daemon=True).start()
        self.host.log(f"started {self.entry.get('id')} via {command} ({source})")

    def alive(self):
        return not self._closed.is_set() and bool(self.process and self.process.poll() is None)

    def close(self):
        self._fail("agent process closed", unexpected=False)
        process = self.process
        if process and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
        self._close_pipes()

    def _close_pipes(self):
        for stream in (self.stdin, self.stdout):
            try:
                if stream:
                    stream.close()
            except (OSError, ValueError):
                pass
        try:
            if self.process and self.process.stderr:
                self.process.stderr.close()
        except (OSError, ValueError):
            pass
        self.stdin = None
        self.stdout = None

    def _fail(self, message, unexpected=True):
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            self.last_error = message
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item["error"] = AcpError(message)
            item["event"].set()
        self.routes.cancel()
        if unexpected:
            for session_id in list(self.sessions):
                if session_id not in self.routes.unbound:
                    self.host.detached(session_id, message, connection=self)
        if self.terminals:
            self.host.close_terminals(None, connection=self)

    def _read_stderr(self):
        try:
            for line in self.process.stderr:
                line = line.rstrip("\n")
                if line:
                    self._stderr_tail = (self._stderr_tail + line + "\n")[-4000:]
                    self.host.log(line)
        except (OSError, ValueError):
            pass

    def _read_stdout(self):
        try:
            for line in self.stdout:
                line = line.strip()
                if not line:
                    continue
                if len(line.encode("utf-8", errors="replace")) > MAX_LINE_BYTES:
                    self.host.log("discarded an oversized ACP message")
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    self.host.log(f"ignored non-JSON ACP output: {line[:200]}")
                    continue
                if isinstance(message, dict):
                    self._dispatch(message)
        except (OSError, ValueError):
            pass
        finally:
            code = None
            try:
                code = self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = None
            detail = self._stderr_tail.strip().splitlines()[-1] if self._stderr_tail.strip() else ""
            reason = f"agent exited with code {code}" if code is not None else "agent stdout closed"
            if detail:
                reason += f": {detail}"
            self._fail(reason)
            self._close_pipes()

    # -- JSON-RPC ----------------------------------------------------------

    def _write(self, payload):
        data = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            stream = self.stdin
            if not stream or not self.alive():
                raise AcpError("agent process is not running")
            try:
                stream.write(data)
                stream.flush()
            except (BrokenPipeError, OSError, ValueError) as error:
                raise AcpError(f"could not write to the agent: {error}") from error

    def request(self, method, params, timeout=60):
        session_id = params.get("sessionId")
        if session_id in self.routes.children:
            raise AcpError("cannot send requests to a child session")
        if not self.alive():
            raise AcpError("agent process is not running")
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            item = {"event": threading.Event(), "result": None, "error": None,
                    "setup": session_id if method in ("session/load", "session/resume") else None}
            self._pending[request_id] = item
        try:
            self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            if not item["event"].wait(timeout):
                raise AcpError(f"`{method}` timed out")
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if item["error"]:
            raise item["error"]
        return item["result"]

    def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _dispatch(self, message):
        if self._closed.is_set() or not isinstance(message.get("id", 0), (int, str)):
            return
        if "id" in message and ("result" in message or "error" in message):
            with self._lock:
                item = self._pending.pop(message.get("id"), None)
            if not item:
                return
            if item.get("setup"):
                # The next line of stdout is live, even if the requesting
                # thread has not yet woken up to process this response.
                with self.routes.lock:
                    self.routes.loading.pop(item["setup"], None)
            error = message.get("error")
            if error and not isinstance(error, dict):
                item["error"] = AcpProtocolError("malformed agent error")
            elif error:
                item["error"] = AcpError(
                    str(error.get("message") or "agent error"),
                    error.get("code"),
                    error.get("data"),
                )
            else:
                item["result"] = message.get("result")
            item["event"].set()
            return
        method = message.get("method")
        if not isinstance(method, str):
            return
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return
        if "id" in message:
            # Agent → client request. Handle out of band so a permission wait
            # or a long command never blocks the reader.
            request_id = message["id"]
            event = None
            if method in ("session/request_permission", "elicitation/create") and isinstance(params.get("sessionId"), str):
                event = threading.Event()
                with self.routes.lock:
                    self.routes.interactions[request_id] = (params.get("sessionId"), event)
            threading.Thread(
                target=self._handle_client_request,
                args=(request_id, method, params, event),
                name=f"acp-client-{method}",
                daemon=True,
            ).start()
            return
        if method == "session/update":
            session_id = params.get("sessionId") or ""
            update = params.get("update") or {}
            self.routes.receive(session_id, update)
        elif method == "$/cancel_request":
            with self.routes.lock:
                request_id = params.get("requestId")
                pending = self.routes.interactions.get(request_id) if isinstance(request_id, (str, int)) else None
                if pending:
                    pending[1].set()
        elif method in {"session/request_permission", "fs/read_text_file", "fs/write_text_file"}:
            self.host.log(f"unexpected notification {method}")

    def _handle_client_request(self, request_id, method, params, event=None):
        try:
            if isinstance(params.get("sessionId"), str):
                self.routes.wait_for_binding(params["sessionId"])
            result = self.handle_request(method, params, event=event)
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except AcpError as error:
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": error.code or -32000, "message": str(error)},
            }
        except Exception as error:  # noqa: BLE001 - protocol boundary
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32603, "message": str(error)},
            }
        if event is not None:
            with self.routes.lock:
                self.routes.interactions.pop(request_id, None)
        try:
            self._write(response)
        except AcpError:
            pass

    # -- client-side methods ----------------------------------------------

    def handle_request(self, method, params, *, event=None):
        session_id = params.get("sessionId")
        if method == "elicitation/create":
            if params.get("mode") != "form" or not isinstance(params.get("message"), str):
                raise AcpError("only form elicitation is supported", -32602)
            try:
                validate_schema(params.get("requestedSchema"))
            except ValueError as error:
                raise AcpError(str(error), -32602) from error
            if "requestId" in params:
                if session_id is not None:
                    raise AcpError("ambiguous elicitation scope", -32602)
                # No conversation owns out-of-session interactions.
                return {"action": "cancel"}
        if not isinstance(session_id, str) or not session_id:
            raise AcpError("sessionId is required", -32602)
        if method in ("session/request_permission", "elicitation/create"):
            form = params if method == "elicitation/create" else None
            result = self.host.permission(
                session_id, params.get("toolCall") or {}, params.get("options") or [],
                connection=self, form=form, event=event,
            )
            return result if form else {"outcome": result}
        if method == "fs/read_text_file":
            return {"content": self.host.read_text(
                params.get("path") or "", params.get("line"), params.get("limit"),
                session_id=session_id, connection=self,
            )}
        if method == "fs/write_text_file":
            self.host.write_text(params.get("path") or "", params.get("content"), session_id=session_id, connection=self)
            return {}
        if method.startswith("terminal/"):
            return self._terminal(method, params)
        raise AcpError(f"unsupported client method `{method}`", -32601)

    def _terminal(self, method, params):
        session_id = params.get("sessionId") or ""
        if method == "terminal/create":
            terminal = self.host.create_terminal(
                session_id,
                params.get("command") or "",
                params.get("args") or [],
                params.get("env") or [],
                params.get("cwd"),
                params.get("outputByteLimit"),
                connection=self,
            )
            return {"terminalId": terminal.id}
        terminal_id = params.get("terminalId") or ""
        with self.routes.lock:
            terminal = self.terminals.get(terminal_id)
            if (not terminal or terminal.session_id != session_id
                    or not self.host.roots_for(session_id, self, "delegate_terminal")):
                raise AcpError(f"unknown terminal `{terminal_id}`")
        if method == "terminal/output":
            return terminal.output()
        if method == "terminal/wait_for_exit":
            if not terminal.done.wait(TERMINAL_TIMEOUT_SECONDS):
                raise AcpError("terminal wait timed out")
            return terminal.exit_status or {"exitCode": None, "signal": None}
        if method == "terminal/kill":
            terminal.kill()
            return {}
        if method == "terminal/release":
            self.host.close_terminals(session_id, connection=self, terminal_id=terminal_id)
            return {}
        raise AcpError(f"unknown terminal method `{method}`")

    # -- ACP session lifecycle --------------------------------------------

    def initialize(self):
        self.start()
        result = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": self.client_capabilities(),
                "clientInfo": {"name": "Orqella Agent Harness", "version": "0.3.0"},
            },
            timeout=90,
        )
        if not isinstance(result, dict):
            raise AcpProtocolError("initialize returned no capabilities")
        version = result.get("protocolVersion")
        if type(version) is not int or version != PROTOCOL_VERSION:
            raise AcpProtocolError(
                f"agent speaks ACP version {version}; this module requires {PROTOCOL_VERSION}"
            )
        self.capabilities = result.get("agentCapabilities") or {}
        self.agent_info = result.get("agentInfo") or {}
        if not isinstance(self.capabilities, dict) or not isinstance(self.agent_info, dict):
            raise AcpProtocolError("invalid agent capabilities or information")
        meta = result.get("_meta")
        steering = meta.get("steering") if isinstance(meta, dict) else None
        self.steering = isinstance(steering, dict) and steering.get("supported") is True
        return result

    def client_capabilities(self):
        capabilities = {
            "session": {"configOptions": {"boolean": {}}, "compaction": {}, "notices": {}},
            "elicitation": {"form": {}}, "subagents": {}, "plan": {},
        }
        if self.entry.get("delegate_fs"):
            capabilities["fs"] = {"readTextFile": True, "writeTextFile": True}
        if self.entry.get("delegate_terminal"):
            capabilities["terminal"] = True
        return capabilities

    def session_capabilities(self):
        capabilities = self.capabilities.get("sessionCapabilities")
        return capabilities if isinstance(capabilities, dict) else {}

    def mcp_servers(self):
        provider = getattr(self.host, "mcp_servers", None)
        if not callable(provider):
            return []
        try:
            servers = provider()
        except Exception:
            return []
        return servers if isinstance(servers, list) else []

    def _setup(self, operation, session_id, cwd, additional_directories):
        params = {"cwd": cwd, "mcpServers": self.mcp_servers()}
        if additional_directories and isinstance(self.session_capabilities().get("additionalDirectories"), dict):
            if not isinstance(additional_directories, list) or not all(
                isinstance(path, str) and os.path.isabs(path) and os.path.isdir(path)
                for path in additional_directories
            ):
                raise AcpError("additional directories must be absolute workspace directories")
            params["additionalDirectories"] = list(additional_directories)
        roots = [os.path.realpath(path) for path in [cwd, *params.get("additionalDirectories", [])]]
        routes = self.routes
        with routes.lock:
            if operation == "new":
                routes.creating += 1
            else:
                if session_id in routes.children or session_id in routes.loading:
                    raise AcpError("cannot attach a child or an attaching session")
                params["sessionId"] = session_id
                routes.forget(session_id)
                routes.loading[session_id] = operation
                self.sessions[session_id] = {"cwd": cwd, "roots": roots}
        try:
            if operation != "new" and getattr(self, "terminals", None):
                self.host.close_terminals(session_id, connection=self)
            result = self.request(f"session/{operation}", params, timeout=300 if operation == "load" else 120)
            if operation == "new":
                sid = result.get("sessionId") if isinstance(result, dict) else None
                if not isinstance(sid, str) or not sid:
                    raise AcpProtocolError("session/new returned no session id")
                with routes.lock:
                    if sid in self.sessions or sid in routes.children:
                        raise AcpProtocolError("session/new returned a duplicate session id")
                    self.sessions[sid] = {"cwd": cwd, "roots": roots}
                    routes.unbound.add(sid)
            return result or {}
        except Exception:
            if operation != "new":
                routes.forget(session_id)
            raise
        finally:
            with routes.lock:
                if operation == "new":
                    routes.creating -= 1
                    routes.ready.notify_all()
                    if not routes.creating and not routes.unbound:
                        routes.early.clear()
                        routes.early_bytes = 0
                else:
                    routes.loading.pop(session_id, None)

    def new_session(self, cwd, additional_directories=None):
        return self._setup("new", None, cwd, additional_directories)

    def bind_session(self, session_id):
        """Publish queued notifications once the local row exists."""
        self.routes.bind(session_id)

    def load_session(self, session_id, cwd, additional_directories=None):
        if additional_directories is None:
            additional_directories = self.roots(session_id)[1:]
        return self._setup("load", session_id, cwd, additional_directories)

    def resume_session(self, session_id, cwd, additional_directories=None):
        return self._setup("resume", session_id, cwd, additional_directories)

    def list_sessions(self, cwd=None, cursor=None):
        if self.session_capabilities().get("list") is None:
            return None
        params = {}
        if cwd:
            params["cwd"] = cwd
        if cursor:
            params["cursor"] = cursor
        return self.request("session/list", params, timeout=30) or {}

    def prompt(self, session_id, blocks):
        if session_id in self.routes.unbound:
            self.bind_session(session_id)
        return self.request(
            "session/prompt",
            {"sessionId": session_id, "prompt": blocks},
            timeout=None,
        )

    def steer(self, session_id, blocks):
        if not self.steering:
            raise AcpError("steering was not advertised")
        result = self.request("_session/steering", {
            "sessionId": session_id, "prompt": blocks,
            "_meta": {"steering": {"idleBehavior": "promptRequired"}},
        }, timeout=30)
        outcome = result.get("outcome") if isinstance(result, dict) else None
        if outcome == "promptRequired":
            raise AcpError("no running turn accepted the steer; send it as a new prompt")
        if outcome not in ("injected", "startedNewTurn"):
            raise AcpError("the agent did not confirm steering")
        return result

    def cancel(self, session_id):
        child = self.routes.children.get(session_id)
        if child:
            caps = child.get("capabilities")
            if (child["root"] in self.routes.loading or not isinstance(caps, dict)
                    or not isinstance(caps.get("cancel"), dict)):
                raise AcpError("child session does not support cancellation")
        try:
            self.notify("session/cancel", {"sessionId": session_id})
        finally:
            self.routes.cancel(session_id)

    def set_config(self, session_id, config_id, value, boolean=False):
        params = {"sessionId": session_id, "configId": config_id, "value": value}
        if boolean:
            params["type"] = "boolean"
        return self.request("session/set_config_option", params, timeout=30)

    def set_mode(self, session_id, mode_id):
        return self.request("session/set_mode", {"sessionId": session_id, "modeId": mode_id}, timeout=30)

    def delete_session(self, session_id):
        if session_id in self.routes.children:
            return False
        self.routes.cancel(session_id, descendants=True)
        try:
            if self.session_capabilities().get("delete") is None:
                return False
            self.request("session/delete", {"sessionId": session_id}, timeout=30)
        except AcpError:
            return False
        finally:
            # The local record is forgotten even if upstream delete failed
            # or wasn't advertised. Revoke its delegated resources either way.
            self.forget_session(session_id)
        return True

    def close_session(self, session_id):
        if session_id in self.routes.children:
            raise AcpError("cannot close a child session")
        self.routes.cancel(session_id, descendants=True)
        if self.session_capabilities().get("close") is not None:
            try:
                self.request("session/close", {"sessionId": session_id}, timeout=15)
            except AcpError:
                pass
        self.forget_session(session_id)

    def forget_session(self, session_id):
        self.routes.forget(session_id)
        self.host.close_terminals(session_id, connection=self)

    def roots(self, session_id):
        with self.routes.lock:
            return self.routes.workspace(session_id)

    def session_cwd(self, session_id):
        roots = self.roots(session_id)
        return roots[0] if roots else ""


def resolve_env_value(value):
    value = str(value or "").strip()
    if value.startswith("${") and value.endswith("}"):
        return os.environ.get(value[2:-1]) or None
    if value.startswith("$") and len(value) > 1:
        return os.environ.get(value[1:]) or None
    return value


def sanitized_env(host_home):
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("ORQELLA_"):
            env.pop(key, None)
    env["HOME"] = host_home
    return env
