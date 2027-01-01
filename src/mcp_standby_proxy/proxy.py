"""Priority-tiered MCP stdio standby and idle-sleep proxy.

Keeps client MCP stdio channels open in lightweight Python standby without
spawning heavyweight child processes until a non-cached request arrives, caches
discovery metadata (initialize, tools/list, resources/list, prompts/list), and
reaps idle on-demand child trees after configurable inactivity (default 240s).
"""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from ._version import VERSION as PROXY_VERSION
from .session import (
    CHANGE_NOTIFICATIONS,
    MAX_PENDING,
    IdlePolicy,
    ReplayContext,
    WarmState,
    strings,
)
from .session import positive_number as _positive_number

DEFAULT_CONFIG_ENV = "MCP_STANDBY_CONFIG"
DEFAULT_HOME_ENV = "MCP_STANDBY_HOME"
DEFAULT_IDLE_SECONDS = 240
DISCOVERY_METHODS = ("initialize", "tools/list", "resources/list", "prompts/list")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
MAX_FRAME_BYTES = 16 * 1024 * 1024
CRLF = bytes((13, 10))
WINDOWS_RESERVED_IDS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class ChildInitializationError(RuntimeError):
    def __init__(self, response: dict[str, Any]) -> None:
        super().__init__("child MCP initialize failed")
        self.response = response


def _valid_server_id(server_id: str) -> bool:
    if not isinstance(server_id, str) or not SAFE_ID.fullmatch(server_id):
        return False
    if server_id.endswith("."):
        return False
    return server_id.split(".", 1)[0].upper() not in WINDOWS_RESERVED_IDS


def _validate_server_config(
    server_id: str, server_cfg: Any, default_idle: float = DEFAULT_IDLE_SECONDS
) -> None:
    if not _valid_server_id(server_id):
        raise ValueError(f"invalid server id: {server_id!r}")
    if not isinstance(server_cfg, dict):
        raise TypeError(f"server config for {server_id!r} must be an object")
    priority = server_cfg.get("priority", "ondemand")
    if priority not in ("always_on", "ondemand"):
        raise ValueError(f"server {server_id!r} priority must be 'always_on' or 'ondemand'")
    args = server_cfg.get("args", [])
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise ValueError(f"server {server_id!r} args must be a list of strings")
    command = server_cfg.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"server {server_id!r} command must be a non-empty string")
    if "idle_seconds" in server_cfg:
        _positive_number(server_cfg["idle_seconds"], f"server {server_id!r} idle_seconds")
    if "sandbox_home" in server_cfg and not isinstance(server_cfg["sandbox_home"], bool):
        raise ValueError(f"server {server_id!r} sandbox_home must be a boolean")
    IdlePolicy.from_config(server_cfg, default_idle)
    env = server_cfg.get("env", {})
    if not isinstance(env, dict) or any(not isinstance(k, str) for k in env):
        raise ValueError(f"server {server_id!r} env must be an object with string keys")


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700 if os.name != "nt" else 0o777)
    if os.name != "nt":
        path.chmod(0o700)


def _pid_is_running(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_is_running(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def _windows_pid_is_running(pid: int) -> bool:
    # Windows os.kill(pid, 0) can terminate a process; only request wait access.
    import ctypes
    from ctypes import wintypes

    if pid > 0xFFFFFFFF:
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: possibly live
    try:
        return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: exited
    finally:
        kernel.CloseHandle(handle)


def _windows_cmd_command_line(cmd: list[str], comspec: str = "cmd.exe") -> str:
    if not cmd:
        raise ValueError("command must not be empty")
    quoted_exe = subprocess.list2cmdline([cmd[0]])
    quoted_args = " ".join(subprocess.list2cmdline([arg]) for arg in cmd[1:])
    inner = quoted_exe if not quoted_args else f"{quoted_exe} {quoted_args}"
    quoted_comspec = subprocess.list2cmdline([comspec])
    return f'{quoted_comspec} /d /s /c "{inner}"'


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def default_home_dir() -> Path:
    """Resolve the default state, cache, and sandbox directory."""
    env_home = os.environ.get(DEFAULT_HOME_ENV)
    if env_home:
        return Path(env_home).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "mcp-standby-proxy"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "mcp-standby-proxy"


def default_config_path() -> Path:
    """Resolve the default JSON config path from env or home directory."""
    env_cfg = os.environ.get(DEFAULT_CONFIG_ENV)
    if env_cfg:
        return Path(env_cfg).expanduser()
    return default_home_dir() / "mcp-standby.json"


def load_config(config_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    path = Path(config_path) if config_path is not None else default_config_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError("config must be a JSON object")
    if "default_idle_seconds" in data:
        _positive_number(data["default_idle_seconds"], "default_idle_seconds")
    servers = data.get("servers", {})
    if not isinstance(servers, dict):
        raise TypeError("config 'servers' must be a JSON object")
    for server_id, server_cfg in servers.items():
        _validate_server_config(
            server_id, server_cfg, data.get("default_idle_seconds", DEFAULT_IDLE_SECONDS)
        )
    data["servers"] = servers
    return data


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    mode = 0o600 if os.name != "nt" else 0o666
    try:
        fd = os.open(tmp, flags, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        if os.name != "nt":
            tmp.chmod(0o600)
        for attempt in range(4):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 3:
                    raise
                # Windows readers and endpoint scanners can briefly deny replacement.
                time.sleep(0.025 * (attempt + 1))
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _reject_constant(_: str) -> Any:
    raise ValueError("non-finite JSON number")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        return _reject_constant(value)
    return number


def _decode_json_object(payload: str) -> dict[str, Any]:
    value = json.loads(payload, parse_constant=_reject_constant, parse_float=_finite_float)
    if not isinstance(value, dict):
        raise TypeError("JSON-RPC payload must be an object")
    return value


def read_framed_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str | None]:
    """Read one bounded newline JSON or Content-Length frame from a buffered stream."""
    while True:
        raw = stream.readline(MAX_FRAME_BYTES + 2)
        if not raw:
            return None, None
        if len(raw) > MAX_FRAME_BYTES + 1 or not raw.endswith(b"\n"):
            raise ValueError("oversized or truncated line")
        text = raw.decode("utf-8", errors="strict")
        stripped = text.strip()
        if not stripped:
            continue
        if stripped.startswith("{") or ":" not in stripped:
            return _decode_json_object(stripped), "jsonl"
        headers: dict[str, str] = {}
        remaining = 8192
        while True:
            remaining -= len(raw)
            if remaining < 0:
                raise ValueError("Content-Length headers are too large")
            if raw in (CRLF, b"\n"):
                break
            header = raw.rstrip(CRLF).decode("ascii", errors="strict")
            key, sep, value = header.partition(":")
            if not sep or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
                raise ValueError("malformed Content-Length header")
            key = key.lower()
            if key in headers:
                raise ValueError("duplicate Content-Length frame header")
            headers[key] = value.strip()
            raw = stream.readline(remaining + 1)
            if not raw.endswith(b"\n"):
                raise ValueError("oversized or incomplete Content-Length headers")
        size = headers.get("content-length", "")
        if not re.fullmatch(r"[0-9]{1,8}", size):
            raise ValueError("invalid Content-Length")
        length = int(size)
        if not 0 < length <= MAX_FRAME_BYTES:
            raise ValueError("Content-Length outside frame limits")
        body = stream.read(length)
        if len(body) != length:
            raise ValueError("truncated Content-Length body")
        return _decode_json_object(body.decode("utf-8", errors="strict")), "lsp"


def encode_message(msg: dict[str, Any], mode: str) -> bytes:
    payload = json.dumps(msg, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(payload) > MAX_FRAME_BYTES:
        raise ValueError("JSON-RPC message exceeds frame limit")
    if mode == "lsp":
        return f"Content-Length: {len(payload)}".encode("ascii") + CRLF * 2 + payload
    return payload + b"\n"


def _valid_rpc_id(value: Any) -> bool:
    return type(value) is int or (isinstance(value, str) and len(value) <= 4096)


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _response(msg: dict[str, Any]) -> bool:
    if ("result" in msg) == ("error" in msg):
        return False
    if "error" in msg:
        err = msg["error"]
        return isinstance(err, dict) and type(err.get("code")) is int and isinstance(err.get("message"), str)
    return True


class _Frames:
    """Bound output memory and reserve control slots against notification floods."""

    def __init__(self) -> None:
        self.items: queue.Queue[tuple[bytes, str | None]] = queue.Queue(64)
        self.lock = threading.Lock()
        self.size = 0

    def put(self, frame: bytes, child_id: str | None = None, *, optional: bool = False) -> bool:
        with self.lock:
            if (self.items.qsize() >= (16 if optional else 63)
                    or self.size + len(frame) > (MAX_FRAME_BYTES if optional else 3 * MAX_FRAME_BYTES)):
                return False
            self.items.put_nowait((frame, child_id))
            self.size += len(frame)
            return True

    def stop(self) -> None:
        with self.lock:
            if self.items.qsize() < 64:
                self.items.put_nowait((b"", None))

    def get(self) -> tuple[bytes, str | None]:
        item = self.items.get()
        with self.lock:
            self.size -= len(item[0])
        return item


def _write_frame(stream: BinaryIO, frame: bytes) -> None:
    # FileIO can write a short frame. One writer keeps frames from interleaving.
    view = memoryview(frame)
    while view:
        written = stream.write(view)
        if not written:
            raise OSError("stdio write made no progress")
        view = view[written:]
    stream.flush()


@dataclass
class _Pending:
    client_id: Any
    method: str
    deadline: float
    facts: dict[str, Any]
    progress: Any = None
    cache_revision: int | None = None
    internal: queue.Queue[dict[str, Any]] | None = None


class StandbyProxy:
    """Lazy stdio proxy for a single configured MCP server."""

    def __init__(
        self,
        server_id: str,
        server_cfg: dict[str, Any],
        *,
        cache_dir: str | os.PathLike[str],
        state_dir: str | os.PathLike[str],
        sandbox_root: str | os.PathLike[str] | None = None,
        poll_interval: float = 1.0,
        request_timeout: float = 60.0,
        init_timeout: float = 45.0,
        in_stream: BinaryIO | None = None,
        out_stream: BinaryIO | None = None,
        err_stream: TextIO | None = None,
    ) -> None:
        _validate_server_config(server_id, server_cfg)
        self.server_id = server_id
        self.cfg = server_cfg
        self.priority = server_cfg.get("priority", "ondemand")
        self.idle = IdlePolicy.from_config(server_cfg, DEFAULT_IDLE_SECONDS)
        self.idle_seconds = self.idle.soft
        self.notification_methods = strings(server_cfg, "forward_notifications")
        self.poll_interval = _positive_number(poll_interval, "poll_interval")
        self.request_timeout = _positive_number(request_timeout, "request_timeout")
        self.init_timeout = _positive_number(init_timeout, "init_timeout")
        self.cache_dir = Path(cache_dir)
        self.state_dir = Path(state_dir)
        self.sandbox_root = (
            Path(sandbox_root)
            if sandbox_root is not None
            else self.state_dir.parent / "sandboxes"
        )
        self.cache_path = self.cache_dir / f"{server_id}.json"
        self.state_path = self.state_dir / f"{server_id}.state.json"
        _ensure_private_dir(self.cache_path.parent)
        _ensure_private_dir(self.state_path.parent)

        self._in_stream = in_stream
        self._out_stream = out_stream
        self._err_stream = err_stream

        self.cache: dict[str, Any] = self._load_cache()
        self.child_lock = threading.RLock()
        self.child: subprocess.Popen[bytes] | None = None
        self.child_frames: _Frames | None = None
        self.child_ready = False
        self.child_notifications_ready = False
        self.warm = WarmState()
        self.client_mode = "jsonl"
        self.client_frames = _Frames()
        self.client_ready = False
        self.client_initialized = False
        self.client_protocol: str | None = None
        self.replay = ReplayContext()
        self.pending: dict[str, _Pending] = {}
        self.cache_revision = 0
        self._request_sequence = 0
        self.last_activity = time.monotonic()
        self.init_params: dict[str, Any] | None = None
        self.wake_count = 0
        self.last_wake_utc: str | None = None
        self.last_sleep_utc: str | None = None
        self.stop_event = threading.Event()
        self.watchdog: threading.Thread | None = None

    def _load_cache(self) -> dict[str, Any]:
        if self.cache_path.is_file():
            try:
                loaded = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except (OSError, json.JSONDecodeError):
                pass
        return {}

    def _save_cache(self) -> None:
        try:
            _atomic_write_json(self.cache_path, self.cache)
        except OSError:
            # A locked cache file must not turn a successful MCP request into a failure.
            return

    def _log_error(self, message: str) -> None:
        stream = self._err_stream if self._err_stream is not None else sys.stderr
        try:
            print(message, file=stream, flush=True)
        except OSError:
            pass

    def _write_state(self, status: str) -> None:
        with self.child_lock:
            proc = self.child
        data = {
            "server_id": self.server_id,
            "priority": self.priority,
            "idle_seconds": self.idle_seconds,
            "hard_idle_seconds": self.idle.hard,
            "stateful": self.idle.stateful,
            "status": status,
            "pid": proc.pid if proc is not None and proc.poll() is None else None,
            "wake_count": self.wake_count,
            "cached_methods": sorted(self.cache.keys()),
            "last_wake_utc": self.last_wake_utc,
            "last_sleep_utc": self.last_sleep_utc,
            "updated_utc": utc_now(),
        }
        try:
            _atomic_write_json(self.state_path, data)
        except OSError:
            pass

    def _send_to_client(self, msg: dict[str, Any], *, optional: bool = False) -> None:
        try:
            frame = encode_message(msg, self.client_mode)
        except (ValueError, RecursionError):
            if optional:
                return
            frame = encode_message(_error(msg.get("id"), -32000, "Response exceeds framing limits"),
                                   self.client_mode)
        if not self.client_frames.put(frame, optional=optional) and not optional:
            self._log_error("client output backlog exceeded; closing child session")
            self.stop_event.set()

    def _client_writer(self) -> None:
        out = self._out_stream if self._out_stream is not None else sys.stdout.buffer.raw
        try:
            while (frame := self.client_frames.get()[0]):
                _write_frame(out, frame)
        except (OSError, ValueError):
            self.stop_event.set()

    def _build_child_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.cfg.get("sandbox_home"):
            _ensure_private_dir(self.sandbox_root)
            sandbox_dir = self.sandbox_root / self.server_id
            _ensure_private_dir(sandbox_dir)
            _ensure_private_dir(sandbox_dir / ".config")
            _ensure_private_dir(sandbox_dir / ".cache")
            env["USERPROFILE"] = str(sandbox_dir)
            env["HOME"] = str(sandbox_dir)
            env["XDG_CONFIG_HOME"] = str(sandbox_dir / ".config")
            env["XDG_CACHE_HOME"] = str(sandbox_dir / ".cache")
        extra_env = self.cfg.get("env") or {}
        env.update({str(k): str(v) for k, v in extra_env.items()})
        return env

    def _kill_child_tree(self, reason: str = "idle") -> None:
        with self.child_lock:
            proc = self.child
            if proc is None:
                return
            self.child = None
            self.child_ready = False
            self.child_notifications_ready = False
            # Fail pending requests before waiting on operating-system teardown.
            # The child lock still prevents a new generation from starting early.
            for child_id, pending in list(self.pending.items()):
                failure = _error(pending.client_id, -32000, f"Child stopped ({reason})")
                self._finish_locked(child_id, failure)
            frames, self.child_frames = self.child_frames, None
            if frames is not None:
                frames.stop()
            pid = proc.pid
            if proc.poll() is None:
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/PID", str(pid), "/T", "/F"],
                            check=False,
                            capture_output=True,
                            creationflags=CREATE_NO_WINDOW,
                            timeout=10,
                        )
                    else:
                        try:
                            os.killpg(os.getpgid(pid), signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        if os.name == "nt":
                            proc.kill()
                        else:
                            try:
                                os.killpg(os.getpgid(pid), signal.SIGKILL)
                            except ProcessLookupError:
                                proc.kill()
                        proc.wait(timeout=5)
                except (OSError, subprocess.SubprocessError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except (OSError, subprocess.SubprocessError):
                        pass
            # Reader and writer own the pipes; closing them here can deadlock on pipe I/O.
            self.last_sleep_utc = utc_now()
            self._write_state("sleeping" if reason == "idle" else "stopped")
            for child_id, pending in list(self.pending.items()):
                self._finish_locked(child_id, _error(pending.client_id, -32000, f"Child stopped ({reason})"))

    def _queue_child_locked(self, msg: dict[str, Any], child_id: str | None = None) -> bool:
        if self.child_frames is None:
            return False
        try:
            frame = encode_message(msg, "jsonl")
        except (ValueError, RecursionError):
            return False
        return self.child_frames.put(frame, child_id)

    def _child_writer(self, proc: subprocess.Popen[bytes], frames: _Frames) -> None:
        assert proc.stdin is not None
        try:
            while True:
                frame, child_id = frames.get()
                with self.child_lock:
                    if not frame or self.child is not proc:
                        return
                    if child_id is not None:
                        pending = self.pending.get(child_id)
                        if pending is None or time.monotonic() >= pending.deadline:
                            continue
                _write_frame(proc.stdin.raw, frame)
        except (OSError, ValueError):
            with self.child_lock:
                if self.child is proc:
                    self._kill_child_tree("writer exited")
        finally:
            proc.stdin.close()

    def _finish_locked(self, child_id: str, msg: dict[str, Any]) -> None:
        pending = self.pending.pop(child_id)
        response = {"jsonrpc": "2.0", "id": pending.client_id}
        response.update({key: msg[key] for key in ("result", "error") if key in msg})
        if pending.internal is not None:
            pending.internal.put_nowait(response)
            return
        self.last_activity = time.monotonic()
        if "result" in response:
            method = pending.method
            if pending.cache_revision is not None and pending.cache_revision == self.cache_revision:
                self.cache[method] = response["result"]
                self._save_cache()
            self.warm.observe(self.idle, method, pending.facts, response["result"])
        self._send_to_client(response)

    def _timeout_locked(self, child_id: str, pending: _Pending) -> None:
        # A timed-out mutation may still have taken effect. Be conservative about warmth.
        self.warm.observe(self.idle, pending.method, pending.facts, None)
        if self.idle.keep_warm and pending.method == "resources/unsubscribe":
            self.warm.uncertain = True
        self._finish_locked(child_id, _error(pending.client_id, -32003, "Child MCP timed out"))

    def _child_request_locked(self, msg: dict[str, Any]) -> None:
        msg_id, method = msg["id"], msg["method"]
        if method == "roots/list" and self.replay.roots is not None:
            reply = {"jsonrpc": "2.0", "id": msg_id, "result": {"roots": self.replay.roots}}
        else:
            reply = _error(msg_id, -32601, "Server-initiated MCP requests are not supported")
        if not self._queue_child_locked(reply):
            self._kill_child_tree("child output backlog")

    def _child_notification_locked(self, method: str, params: Any) -> None:
        invalidated = CHANGE_NOTIFICATIONS.get(method)
        if invalidated is not None:
            self.cache_revision += 1
            if self.cache.pop(invalidated, None) is not None:
                self._save_cache()
        if not self.child_notifications_ready or not self.client_ready or method not in self.notification_methods:
            return
        if not isinstance(params, dict):
            return
        if method == "notifications/progress":
            token = params.get("progressToken")
            if not _valid_rpc_id(token) or not any(
                pending.internal is None and pending.progress == token for pending in self.pending.values()
            ):
                return
        self._send_to_client({"jsonrpc": "2.0", "method": method, "params": params}, optional=True)

    def _child_reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        try:
            while not self.stop_event.is_set():
                msg, _ = read_framed_message(proc.stdout)
                if msg is None:
                    break
                if msg.get("jsonrpc") != "2.0":
                    continue
                msg_id, method = msg.get("id"), msg.get("method")
                with self.child_lock:
                    if self.child is not proc:
                        return
                    if isinstance(method, str):
                        if "id" not in msg:
                            self._child_notification_locked(method, msg.get("params", {}))
                        elif _valid_rpc_id(msg_id):
                            self._child_request_locked(msg)
                    elif "method" not in msg and isinstance(msg_id, str) and _response(msg):
                        pending = self.pending.get(msg_id)
                        if pending is not None:
                            if time.monotonic() >= pending.deadline:
                                self._timeout_locked(msg_id, pending)
                            else:
                                self._finish_locked(msg_id, msg)
        except (OSError, ValueError, TypeError, RecursionError):
            self._log_error(f"child reader failed for {self.server_id} (I/O or invalid frame)")
        finally:
            with self.child_lock:
                if self.child is proc:
                    self._kill_child_tree("reader exited")
            proc.stdout.close()

    def _internal_rpc_locked(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        child_id = self._next_id_locked()
        result: queue.Queue[dict[str, Any]] = queue.Queue(1)
        self.pending[child_id] = _Pending(None, method, time.monotonic() + self.init_timeout, {},
                                          internal=result)
        if not self._queue_child_locked({"jsonrpc": "2.0", "id": child_id,
                                         "method": method, "params": params}, child_id):
            self.pending.pop(child_id)
            return _error(None, -32002, "Child input unavailable")
        # Only the input owner starts a generation; the reader can finish the handshake.
        self.child_lock.release()
        try:
            return result.get(timeout=self.init_timeout)
        except queue.Empty:
            return _error(None, -32003, "Child initialization timed out")
        finally:
            self.child_lock.acquire()
            self.pending.pop(child_id, None)

    def _next_id_locked(self) -> str:
        self._request_sequence += 1
        return f"__standby_request_{self._request_sequence}__"

    def _ensure_child_locked(self) -> None:
        if self.child_ready and self.child is not None and self.child.poll() is None:
            return
        if self.child is not None:
            self._kill_child_tree("child exited")
        if self.stop_event.is_set():
            raise ChildInitializationError(_error(None, -32000, "Proxy stopped"))
        cmd = [str(self.cfg["command"]), *self.cfg.get("args", [])]
        resolved = shutil.which(cmd[0])
        if resolved:
            cmd[0] = resolved
        if os.name == "nt" and cmd[0].lower().endswith((".cmd", ".bat")):
            cmd = _windows_cmd_command_line(
                cmd, os.environ.get("COMSPEC", "cmd.exe")
            )
        env = self._build_child_env()
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": self._err_stream if self._err_stream is not None else sys.stderr,
            "cwd": self.cfg.get("cwd") or None,
            "env": env,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        self.child = proc
        self.wake_count += 1
        self.last_wake_utc = utc_now()
        frames = self.child_frames = _Frames()
        self.warm = WarmState()
        threading.Thread(target=self._child_writer, args=(proc, frames), daemon=True).start()
        threading.Thread(target=self._child_reader_loop, args=(proc,), daemon=True).start()

        params = dict(self.init_params) if self.init_params is not None else {
            "protocolVersion": "2024-11-05",
            "clientInfo": {"name": "mcp-standby-proxy", "version": PROXY_VERSION},
        }
        # The proxy terminates the client capability boundary, not just the transport.
        params["capabilities"] = {"roots": {"listChanged": False}} if self.replay.roots is not None else {}
        response = self._internal_rpc_locked("initialize", params)
        result = response.get("result")
        if not isinstance(result, dict) or self.child is not proc:
            self._kill_child_tree("initialize failed")
            raise ChildInitializationError(response if "error" in response else
                                           _error(None, -32000, "Invalid child initialize response"))
        if self.client_protocol is not None and result.get("protocolVersion") != self.client_protocol:
            self._kill_child_tree("protocol changed")
            raise ChildInitializationError(_error(None, -32000, "Child protocol changed; reconnect client"))
        if not self._queue_child_locked({"jsonrpc": "2.0", "method": "notifications/initialized"}):
            self._kill_child_tree("initialize failed")
            raise ChildInitializationError(_error(None, -32002, "Child initialization write unavailable"))
        self.child_notifications_ready = True
        if self.replay.log_level is not None:
            capabilities = result.get("capabilities")
            if not isinstance(capabilities, dict) or "logging" not in capabilities:
                self._kill_child_tree("reconnect settings unsupported")
                raise ChildInitializationError(_error(None, -32000, "Child does not advertise logging"))
            configured = self._internal_rpc_locked("logging/setLevel", {"level": self.replay.log_level})
            if "result" not in configured or self.child is not proc:
                self._kill_child_tree("reconnect settings failed")
                raise ChildInitializationError(_error(None, -32000, "Child rejected reconnect settings"))
        self.cache["initialize"] = result
        self._save_cache()
        self.child_ready = True
        self.last_activity = time.monotonic()
        self._write_state("running")

    def _watchdog_loop(self) -> None:
        while not self.stop_event.wait(min(self.poll_interval, self.request_timeout)):
            with self.child_lock:
                # EOF can be delayed by inherited output handles after the parent exits.
                if self.child is not None and self.child.poll() is not None:
                    self._kill_child_tree("child exited")
                    continue
                now = time.monotonic()
                for child_id, pending in list(self.pending.items()):
                    if now >= pending.deadline:
                        self._timeout_locked(child_id, pending)
                if (self.priority == "ondemand" and self.child_ready and not self.pending
                        and self.idle.should_reap(now - self.last_activity, self.warm.warm)):
                    self._kill_child_tree("idle")
        self._kill_child_tree("shutdown")

    def _client_notification_locked(self, method: str, params: Any) -> None:
        if method == "notifications/initialized" and self.client_initialized:
            self.client_ready = True
        elif method == "notifications/cancelled" and isinstance(params, dict):
            req_id = params.get("requestId")
            if _valid_rpc_id(req_id):
                for child_id, pending in self.pending.items():
                    if pending.internal is None and pending.client_id == req_id and pending.method != "initialize":
                        self._queue_child_locked({"jsonrpc": "2.0", "method": method,
                                                  "params": {"requestId": child_id}})
                        break

    def _set_initialize_locked(self, params: Any) -> bool:
        """Accept an explicit, session-local declaration before the first init only."""
        if self.client_initialized:
            return True
        if params is not None and not isinstance(params, dict):
            return False
        data = params or {}
        protocol = data.get("protocolVersion", "2024-11-05")
        info = data.get("clientInfo", {"name": "mcp-standby-proxy", "version": PROXY_VERSION})
        if not isinstance(protocol, str) or len(protocol) > 32 or not isinstance(info, dict):
            return False
        identity = {key: info.get(key) for key in ("name", "version")}
        if any(not isinstance(value, str) or not value or len(value) > 256 for value in identity.values()):
            return False
        replay = ReplayContext()
        if "_standbyReplay" in data:
            if not self.cfg.get("replay_context"):
                return False
            try:
                replay = ReplayContext.parse(data["_standbyReplay"])
            except ValueError:
                return False
        self.replay = replay
        self.init_params = {"protocolVersion": protocol, "clientInfo": identity}
        return True

    def _reply_initialize_locked(self, msg_id: Any) -> None:
        result = self.cache["initialize"]
        protocol = result.get("protocolVersion")
        if isinstance(protocol, str):
            self.client_protocol = protocol
        self.client_initialized = True
        self._send_to_client({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def handle_message(self, msg: dict[str, Any]) -> None:
        method, msg_id, params = msg.get("method"), msg.get("id"), msg.get("params")
        if msg.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
            self._send_to_client(_error(msg_id if _valid_rpc_id(msg_id) else None, -32600, "Invalid request"))
            return
        if "id" not in msg:
            with self.child_lock:
                self._client_notification_locked(method, params)
            return
        if not _valid_rpc_id(msg_id):
            self._send_to_client(_error(None, -32600, "Invalid request ID"))
            return
        force_live = False
        if isinstance(params, dict):
            params = dict(params)
            force_live = params.pop("_refresh", False) is True
        with self.child_lock:
            if any(item.client_id == msg_id for item in self.pending.values()):
                # Do not emit another reply with the ID of a live request.
                self._send_to_client(_error(None, -32600, "Duplicate active request ID"))
                return
            if method == "ping":
                self._send_to_client({"jsonrpc": "2.0", "id": msg_id, "result": {}})
                return
            if force_live and self.pending:
                self._send_to_client(_error(msg_id, -32004, "Refresh requires an idle child"))
                return
            if method == "initialize" and not self.client_initialized and self.pending:
                self._send_to_client(_error(msg_id, -32004, "Initialize requires an idle child"))
                return
            if method == "initialize" and not self._set_initialize_locked(params):
                self._send_to_client(_error(msg_id, -32602, "Invalid or disabled initialize replay declaration"))
                return
            can_cache = method in DISCOVERY_METHODS and (method == "initialize" or params in (None, {}))
            cached = self.cache.get(method)
            if method == "initialize" and isinstance(cached, dict):
                offered = (self.init_params or {}).get("protocolVersion")
                wrong_protocol = isinstance(offered, str) and cached.get("protocolVersion") != offered
                if not self.client_initialized and self.child_ready and (wrong_protocol or self.replay != ReplayContext()):
                    self._kill_child_tree("client initialize")
                elif not force_live and (self.child_ready or (
                    self.priority == "ondemand" and not wrong_protocol
                )):
                    self._reply_initialize_locked(msg_id)
                    return
            elif (self.priority == "ondemand" and not force_live and can_cache and isinstance(cached, dict)):
                self._send_to_client({"jsonrpc": "2.0", "id": msg_id, "result": cached})
                return
            if len(self.pending) >= MAX_PENDING:
                self._send_to_client(_error(msg_id, -32004, "Too many in-flight requests"))
                return
            if force_live:
                self._kill_child_tree("refresh")
                if can_cache and method != "initialize":
                    self.cache.pop(method, None)
                    self._save_cache()
            try:
                self._ensure_child_locked()
            except ChildInitializationError as exc:
                self._send_to_client(dict(exc.response, id=msg_id))
                return
            except (OSError, ValueError):
                self._send_to_client(_error(msg_id, -32001, "Child could not start"))
                return
            if method == "initialize":
                self._reply_initialize_locked(msg_id)
                return
            self._dispatch_locked(msg_id, method, params, can_cache)

    def _dispatch_locked(self, msg_id: Any, method: str, params: Any, can_cache: bool) -> None:
        facts: dict[str, Any] = {}
        progress = None
        if isinstance(params, dict):
            facts = {key: params[key] for key in ("name", "uri")
                     if isinstance(params.get(key), str) and len(params[key]) <= 4096}
            meta = params.get("_meta")
            if isinstance(meta, dict) and _valid_rpc_id(meta.get("progressToken")):
                progress = meta["progressToken"]
        if self.idle.keep_warm and method in ("resources/subscribe", "resources/unsubscribe") and any(
            item.method in ("resources/subscribe", "resources/unsubscribe")
            and item.facts.get("uri") == facts.get("uri") for item in self.pending.values()
        ):
            # Response order alone cannot determine which operation the child applied last.
            self.warm.uncertain = True
        child_id = self._next_id_locked()
        self.pending[child_id] = _Pending(msg_id, method, time.monotonic() + self.request_timeout,
                                          facts, progress, self.cache_revision if can_cache else None)
        forwarded = {"jsonrpc": "2.0", "id": child_id, "method": method}
        if params is not None:
            forwarded["params"] = params
        if not self._queue_child_locked(forwarded, child_id):
            self.pending.pop(child_id)
            self._send_to_client(_error(msg_id, -32002, "Child input backlog or frame limit"))
        else:
            self.last_activity = time.monotonic()

    def serve(self) -> None:
        in_stream = self._in_stream if self._in_stream is not None else sys.stdin.buffer
        writer = threading.Thread(target=self._client_writer, daemon=True)
        writer.start()
        self._write_state("standby")
        if self.priority == "ondemand" and self.idle.stateful:
            self._log_error(f"warning: {self.server_id} is stateful + ondemand; reaping loses child RAM; "
                            "use always_on when uninterrupted state matters")
        self.watchdog = threading.Thread(target=self._watchdog_loop, daemon=True)
        self.watchdog.start()
        try:
            if self.priority == "always_on":
                with self.child_lock:
                    try:
                        self._ensure_child_locked()
                    except (ChildInitializationError, OSError, ValueError):
                        self._log_error(f"always-on child could not initialize for {self.server_id}")
            mode_seen = False
            while not self.stop_event.is_set():
                try:
                    msg, mode = read_framed_message(in_stream)
                except (OSError, ValueError, TypeError, RecursionError):
                    self._send_to_client(_error(None, -32700, "Parse error"))
                    break
                if msg is None:
                    break
                if not mode_seen:
                    self.client_mode = mode or "jsonl"
                    mode_seen = True
                elif mode != self.client_mode:
                    self._send_to_client(_error(None, -32700, "Client framing mode changed"))
                    break
                self.handle_message(msg)
        finally:
            with self.child_lock:
                self._kill_child_tree("eof")
                self.stop_event.set()
                self._write_state("stopped")
            self.client_frames.stop()
            writer.join(timeout=1)


def print_status(
    config_path: str | os.PathLike[str],
    *,
    home_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    base_dir = Path(home_dir).expanduser() if home_dir is not None else default_home_dir()
    state_dir = base_dir / "state"
    cache_dir = base_dir / "cache"
    rows = []
    for sid, scfg in cfg.get("servers", {}).items():
        st_file = state_dir / f"{sid}.state.json"
        ca_file = cache_dir / f"{sid}.json"
        if st_file.is_file():
            try:
                st = json.loads(st_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                st = {"status": "unknown"}
        else:
            st = {"status": "uninitialized"}
        pid = st.get("pid")
        status = st.get("status")
        if status == "running" and not _pid_is_running(pid):
            status = "stopped"
            pid = None
        idle = IdlePolicy.from_config(scfg, cfg.get("default_idle_seconds", DEFAULT_IDLE_SECONDS))
        rows.append(
            {
                "server": sid,
                "priority": scfg.get("priority", "ondemand"),
                "idle_seconds": idle.soft,
                "hard_idle_seconds": idle.hard,
                "stateful": idle.stateful,
                "status": status,
                "pid": pid,
                "wake_count": st.get("wake_count", 0),
                "cached": ca_file.is_file(),
            }
        )
    summary = {"servers": rows, "total": len(rows)}
    print(json.dumps(summary, indent=2))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp-standby-proxy",
        description=(
            "Keep MCP stdio channels open in lightweight standby, cache discovery "
            "responses, and stop idle child process trees after inactivity."
        ),
    )
    parser.add_argument("--server", help="Server ID from the standby JSON config")
    parser.add_argument(
        "--config",
        default=None,
        help=f"Path to standby JSON config (env: {DEFAULT_CONFIG_ENV})",
    )
    parser.add_argument(
        "--home",
        default=None,
        help=f"Directory for cache, state, and sandbox homes (env: {DEFAULT_HOME_ENV})",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print standby status for all configured servers",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {PROXY_VERSION}",
    )
    args = parser.parse_args(argv)

    try:
        config_path = Path(args.config).expanduser() if args.config else default_config_path()
        home_dir = Path(args.home).expanduser() if args.home else default_home_dir()

        if args.status:
            print_status(config_path, home_dir=home_dir)
            return 0
        if not args.server:
            parser.error("--server or --status is required")

        cfg = load_config(config_path)
        servers = cfg.get("servers", {})
        if args.server not in servers:
            parser.error(f"unknown server id {args.server!r}")

        scfg = dict(servers[args.server])
        scfg.setdefault("idle_seconds", cfg.get("default_idle_seconds", DEFAULT_IDLE_SECONDS))
        proxy = StandbyProxy(
            args.server,
            scfg,
            cache_dir=home_dir / "cache",
            state_dir=home_dir / "state",
            sandbox_root=home_dir / "sandboxes",
        )
        proxy.serve()
        return 0
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"mcp-standby-proxy: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
