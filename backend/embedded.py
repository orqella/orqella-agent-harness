"""Embedded TUI terminals owned by the Agent Harness sidecar.

A harness with a `tui` destination can be shown directly inside the Agent
Harness page. These PTYs are intentionally separate from the Terminal module's
tabbed page: the Agent Harness sidecar owns them, and the Terminal page never
lists or attaches to them.
"""
from __future__ import annotations

import json
import os
import platform
import queue
import signal
import struct
import threading
import time
import uuid
from pathlib import Path

import acp
import registry

PLATFORM = platform.system()
IS_WINDOWS = PLATFORM == "Windows"
REPLAY_CHUNK = 32 * 1024
BUFFER_LIMIT = 512 * 1024

if IS_WINDOWS:
    try:
        from winpty import PtyProcess  # type: ignore
    except ImportError:
        PtyProcess = None  # type: ignore
else:
    import fcntl
    import pty
    import termios


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def clamp_size(cols, rows) -> tuple[int, int]:
    try:
        cols = max(2, min(400, int(cols or 120)))
        rows = max(2, min(200, int(rows or 30)))
    except (TypeError, ValueError):
        cols, rows = 120, 30
    return cols, rows


class Client:
    def __init__(self) -> None:
        self.queue: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=1200)
        self.alive = True

    def send(self, kind: str, payload: object) -> None:
        if not self.alive:
            return
        try:
            self.queue.put_nowait((kind, payload))
        except queue.Full:
            pass


class UnixPty:
    def __init__(self, command: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
        pid, master = pty.fork()
        if pid == 0:  # child
            try:
                os.chdir(cwd)
                os.execvpe(command[0], command, env)
            except BaseException as error:  # noqa: BLE001 - child must exit
                try:
                    os.write(2, f"\r\nAgent Harness terminal: {error}\r\n".encode())
                finally:
                    os._exit(127)
        self.pid = pid
        self.master = master
        self.resize(cols, rows)

    def read(self) -> bytes:
        return os.read(self.master, 65536)

    def write(self, data: bytes) -> None:
        os.write(self.master, data)

    def resize(self, cols: int, rows: int) -> None:
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        try:
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def close(self) -> None:
        try:
            os.close(self.master)
        except OSError:
            pass
        try:
            pid, _status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                return
        except (ChildProcessError, OSError):
            pass
        try:
            pgid = os.getpgid(self.pid)
        except OSError:
            pgid = None
        if pgid is None:
            return
        for sig, wait_seconds in ((signal.SIGHUP, 0.15), (signal.SIGTERM, 0.15), (signal.SIGKILL, 0.15)):
            try:
                os.killpg(pgid, sig)
            except OSError:
                try:
                    os.waitpid(self.pid, os.WNOHANG)
                except (ChildProcessError, OSError):
                    pass
                return
            deadline = time.time() + wait_seconds
            while time.time() < deadline:
                try:
                    pid, _ = os.waitpid(self.pid, os.WNOHANG)
                except (ChildProcessError, OSError):
                    return
                if pid:
                    return
                time.sleep(0.01)
        try:
            os.waitpid(self.pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            pass


class WindowsPty:
    def __init__(self, command: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
        if PtyProcess is None:
            raise RuntimeError(
                "Windows terminal support needs pywinpty. Restart the module so Orqella can install backend/requirements.txt in its managed environment."
            )
        self.process = PtyProcess.spawn(
            command,
            cwd=cwd,
            env=env,
            dimensions=(rows, cols),
        )
        self.resize(cols, rows)

    def read(self) -> bytes:
        value = self.process.read(65536)
        if value is None or value == "":
            raise EOFError
        return value.encode("utf-8", "replace") if isinstance(value, str) else value

    def write(self, data: bytes) -> None:
        self.process.write(data.decode("utf-8", "replace"))

    def resize(self, cols: int, rows: int) -> None:
        try:
            self.process.setwinsize(rows, cols)
        except (AttributeError, OSError):
            pass

    def close(self) -> None:
        try:
            self.process.terminate(force=True)
        except (AttributeError, OSError):
            pass


class EmbeddedSession:
    def __init__(
        self,
        harness_id: str,
        title: str,
        command: list[str],
        cwd: str,
        cols: int,
        rows: int,
        env: dict[str, str],
    ):
        self.id = uuid.uuid4().hex[:12]
        self.harness_id = harness_id
        self.title = title
        self.command = command
        self.cwd = cwd
        self.cols = cols
        self.rows = rows
        self.signature = json.dumps([command, cwd], sort_keys=True)
        self.created_at = now_iso()
        self.status = "running"
        self.exit_code: int | None = None
        self.closed = False
        self.last_activity = time.time()
        self.lock = threading.Lock()
        self.clients: set[Client] = set()
        self.buffer = bytearray()
        self.buffer_max = BUFFER_LIMIT
        if IS_WINDOWS:
            self.pty = WindowsPty(command, cwd, env, cols, rows)
        else:
            self.pty = UnixPty(command, cwd, env, cols, rows)
        self.reader = threading.Thread(target=self._read_loop, name=f"embed-{self.id}", daemon=True)
        self.reader.start()

    def _read_loop(self) -> None:
        while True:
            try:
                data = self.pty.read()
            except (EOFError, OSError):
                break
            if not data:
                break
            with self.lock:
                self.last_activity = time.time()
                self.buffer.extend(data)
                if len(self.buffer) > self.buffer_max:
                    del self.buffer[: len(self.buffer) - self.buffer_max]
                clients = list(self.clients)
            for client in clients:
                client.send("data", data)
        with self.lock:
            self.status = "exited"
            clients = list(self.clients)
        self._reap_exit()
        for client in clients:
            client.send("event", {"type": "exit", "session": self.info_unlocked()})
        if self.exit_code is None:
            self.exit_code = 0

    def _reap_exit(self) -> None:
        if IS_WINDOWS or not hasattr(self.pty, "pid"):
            return
        try:
            pid, status = os.waitpid(self.pty.pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            return
        if not pid:
            return
        if os.WIFEXITED(status):
            self.exit_code = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            self.exit_code = 128 + os.WTERMSIG(status)

    def info_unlocked(self) -> dict:
        return {
            "id": self.id,
            "harness": self.harness_id,
            "title": self.title,
            "status": self.status,
            "cwd": self.cwd,
            "command": Path(self.command[0]).name,
            "cols": self.cols,
            "rows": self.rows,
            "created_at": self.created_at,
            "last_activity": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.last_activity)),
            "attached": len(self.clients),
        }

    def info(self) -> dict:
        with self.lock:
            return self.info_unlocked()

    def attach(self) -> Client:
        client = Client()
        with self.lock:
            client.queue.put_nowait(("event", {"type": "ready", "session": self.info_unlocked()}))
            for start in range(0, len(self.buffer), REPLAY_CHUNK):
                client.queue.put_nowait(("data", bytes(self.buffer[start : start + REPLAY_CHUNK])))
            self.clients.add(client)
        return client

    def detach(self, client: Client) -> None:
        client.alive = False
        with self.lock:
            self.clients.discard(client)

    def write(self, data: str) -> None:
        if self.status != "running" or not data:
            return
        try:
            self.pty.write(data.encode("utf-8", "replace"))
            with self.lock:
                self.last_activity = time.time()
        except OSError:
            pass

    def resize(self, cols: int, rows: int) -> None:
        cols, rows = clamp_size(cols, rows)
        with self.lock:
            self.cols = cols
            self.rows = rows
        self.pty.resize(cols, rows)

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.status = "exited"
            clients = list(self.clients)
        self.pty.close()
        for client in clients:
            client.send("event", {"type": "exit", "session": self.info_unlocked()})


class EmbeddedTerminals:
    """One embedded TUI per harness, owned by the Agent Harness sidecar."""

    def __init__(self, manager):
        self.manager = manager
        self.sessions: dict[str, EmbeddedSession] = {}
        self.lock = threading.RLock()

    def start(self, harness_id: str, cwd: str = "", cols=120, rows=30) -> dict:
        harness_id = str(harness_id or "").strip()
        entry = self.manager.entry(harness_id)
        if not entry:
            raise KeyError(harness_id)
        if entry.get("enabled", True) is False:
            raise ValueError("this harness is disabled")
        tui = entry.get("tui") or {}
        command_name = str(tui.get("command") or "").strip()
        if not command_name:
            raise ValueError("this harness has no terminal command")
        binary = registry.resolve_binary(command_name)
        if not binary:
            hint = str(entry.get("login_hint") or "").strip()
            raise ValueError(
                f"`{command_name}` was not found on PATH."
                + (f" {hint}" if hint else "")
            )
        command = [binary, *[str(item) for item in tui.get("args") or []]]
        try:
            cwd = self.manager.normalize_cwd(cwd)
        except ValueError:
            cwd = self.manager.normalize_cwd("")
        cols, rows = clamp_size(cols, rows)
        env = acp.sanitized_env(self.manager.host_home_dir)
        env.update(
            {
                "TERM": "xterm-256color",
                "COLORTERM": "truecolor",
                "TERM_PROGRAM": "Orqella",
            }
        )
        for key, value in (entry.get("env") or {}).items():
            resolved = acp.resolve_env_value(value)
            if resolved is not None:
                env[str(key)] = str(resolved)
        title = f"{entry.get('label') or harness_id} TUI"
        signature = json.dumps([command, cwd], sort_keys=True)
        with self.lock:
            current = self.sessions.get(harness_id)
            if current and current.status == "running" and current.signature == signature:
                current.resize(cols, rows)
                return {"session": current.info(), "created": False}
            if current and current.status == "running":
                raise ValueError("this harness already has a running TUI with a different command or folder; restart it explicitly")
            if current:
                current.close()
                self.sessions.pop(harness_id, None)
            # Independent views can own different harnesses. Opening one must
            # not terminate another view's process.
            session = EmbeddedSession(
                harness_id=harness_id,
                title=title,
                command=command,
                cwd=cwd,
                cols=cols,
                rows=rows,
                env=env,
            )
            self.sessions[harness_id] = session
        return {"session": session.info(), "created": True}

    def status(self) -> dict:
        with self.lock:
            return {
                "sessions": [
                    session.info()
                    for session in sorted(self.sessions.values(), key=lambda item: item.created_at)
                ]
            }

    def get(self, session_id: str) -> EmbeddedSession | None:
        with self.lock:
            for session in self.sessions.values():
                if session.id == session_id:
                    return session
        return None

    def close(self, harness_id: str) -> bool:
        with self.lock:
            session = self.sessions.pop(str(harness_id or ""), None)
        if not session:
            return False
        session.close()
        return True

    def close_all(self) -> None:
        with self.lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for session in sessions:
            session.close()
