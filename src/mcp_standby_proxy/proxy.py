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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from ._version import VERSION as PROXY_VERSION

DEFAULT_CONFIG_ENV = "MCP_STANDBY_CONFIG"
DEFAULT_HOME_ENV = "MCP_STANDBY_HOME"
DEFAULT_IDLE_SECONDS = 240
DISCOVERY_METHODS = ("initialize", "tools/list", "resources/list", "prompts/list")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
MAX_FRAME_BYTES = 16 * 1024 * 1024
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


def _positive_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive number")
    return number


def _validate_server_config(server_id: str, server_cfg: Any) -> None:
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
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        return not (
            os.name == "nt"
            and (exc.errno == errno.EINVAL or getattr(exc, "winerror", None) == 87)
        )
    return True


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
        _validate_server_config(server_id, server_cfg)
        if "idle_seconds" not in server_cfg and "default_idle_seconds" in data:
            _positive_number(data["default_idle_seconds"], "default_idle_seconds")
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
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _decode_json_object(payload: bytes | str) -> dict[str, Any]:
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise TypeError("JSON-RPC payload must be an object")
    return value


def read_framed_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str | None]:
    """Read newline-delimited JSON or LSP Content-Length framed JSON-RPC."""
    while True:
        raw = stream.readline()
        if not raw:
            return None, None
        text = raw.decode("utf-8", errors="strict")
        stripped = text.strip()
        if not stripped:
            continue
        if stripped.startswith("{") or ":" not in stripped:
            return _decode_json_object(stripped), "jsonl"

        first_header = stripped.split(":", 1)[0].strip()
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", first_header):
            return _decode_json_object(stripped), "jsonl"

        headers: dict[str, str] = {}
        header_lines = [text]
        total_header_bytes = len(raw)
        while True:
            line = stream.readline()
            if not line:
                raise ValueError("incomplete Content-Length headers")
            total_header_bytes += len(line)
            if total_header_bytes > 8192:
                raise ValueError("Content-Length headers are too large")
            if line in (b"\r\n", b"\n"):
                break
            header_text = line.decode("ascii", errors="strict").strip()
            if ":" not in header_text:
                raise ValueError("malformed Content-Length header")
            key, value = header_text.split(":", 1)
            normalized_key = key.strip().lower()
            if not normalized_key:
                raise ValueError("malformed Content-Length header")
            if normalized_key in headers:
                raise ValueError(f"duplicate {normalized_key} header")
            headers[normalized_key] = value.strip()

        first = header_lines[0].strip()
        if ":" not in first:
            raise ValueError("invalid JSON-RPC message")
        key, value = first.split(":", 1)
        normalized_key = key.strip().lower()
        if normalized_key in headers:
            raise ValueError(f"duplicate {normalized_key} header")
        headers[normalized_key] = value.strip()

        raw_length = headers.get("content-length")
        if raw_length is None:
            raise ValueError("missing Content-Length header")
        try:
            length = int(raw_length, 10)
        except ValueError as exc:
            raise ValueError("Content-Length must be an integer") from exc
        if length < 0 or length > MAX_FRAME_BYTES:
            raise ValueError(f"Content-Length must be between 0 and {MAX_FRAME_BYTES}")
        body = stream.read(length)
        if len(body) != length:
            raise ValueError("truncated Content-Length body")
        return _decode_json_object(body.decode("utf-8", errors="strict")), "lsp"


def encode_message(msg: dict[str, Any], mode: str) -> bytes:
    payload = json.dumps(msg, separators=(",", ":")).encode("utf-8")
    if mode == "lsp":
        return f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
    return payload + b"\n"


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
        self.idle_seconds = _positive_number(
            server_cfg.get("idle_seconds", DEFAULT_IDLE_SECONDS), "idle_seconds"
        )
        self.poll_interval = float(poll_interval)
        self.request_timeout = float(request_timeout)
        self.init_timeout = float(init_timeout)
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
        self.stdout_lock = threading.Lock()
        self.child_lock = threading.RLock()
        self.child: subprocess.Popen[bytes] | None = None
        self.child_reader: threading.Thread | None = None
        self.client_mode = "jsonl"
        self.pending: dict[Any, queue.Queue[dict[str, Any]]] = {}
        self._request_sequence = 0
        self.in_flight = 0
        self.last_activity = time.monotonic()
        self.init_params: Any | None = None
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

    def _send_to_client(self, msg: dict[str, Any]) -> None:
        out = self._out_stream if self._out_stream is not None else sys.stdout.buffer
        raw = encode_message(msg, self.client_mode)
        with self.stdout_lock:
            out.write(raw)
            out.flush()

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
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            for req_id, pending_queue in list(self.pending.items()):
                try:
                    pending_queue.put_nowait(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32000, "message": f"Child stopped ({reason})"},
                        }
                    )
                except queue.Full:
                    pass
            self.pending.clear()
            self.last_sleep_utc = utc_now()
            self._write_state("sleeping" if reason == "idle" else "stopped")

    def _send_child_response_locked(self, proc: subprocess.Popen[bytes], msg: dict[str, Any]) -> None:
        if proc.stdin is None or proc.poll() is not None:
            return
        try:
            proc.stdin.write(encode_message(msg, "jsonl"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self._log_error(f"child response write failed for {self.server_id}: {exc}")

    def _child_reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            while not self.stop_event.is_set() and proc.stdout is not None:
                msg, _ = read_framed_message(proc.stdout)
                if msg is None:
                    break
                msg_id = msg.get("id")
                with self.child_lock:
                    if msg_id is not None and "method" in msg:
                        # The proxy does not expose child-initiated requests to clients yet.
                        self._send_child_response_locked(
                            proc,
                            {
                                "jsonrpc": "2.0",
                                "id": msg_id,
                                "error": {
                                    "code": -32601,
                                    "message": "Server-initiated MCP requests are not supported",
                                },
                            },
                        )
                        continue
                    pending_queue = self.pending.pop(msg_id, None) if msg_id is not None else None
                if pending_queue is not None:
                    pending_queue.put(msg)
                elif msg_id is None:
                    self._send_to_client(msg)
        except Exception as exc:  # noqa: BLE001 - log unexpected reader failures and drain pending calls
            self._log_error(
                f"child reader failed for {self.server_id}: {type(exc).__name__}: {exc}"
            )
        finally:
            with self.child_lock:
                for req_id, pending_queue in list(self.pending.items()):
                    try:
                        pending_queue.put_nowait(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {
                                    "code": -32000,
                                    "message": "Child reader stopped before a response arrived",
                                },
                            }
                        )
                    except queue.Full:
                        pass
                self.pending.clear()
                if not self.stop_event.is_set() and self.child is proc:
                    self._kill_child_tree(reason="reader exited")

    def _ensure_child_locked(self) -> subprocess.Popen[bytes]:
        if self.child is not None and self.child.poll() is None:
            return self.child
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
        self.child_reader = threading.Thread(
            target=self._child_reader_loop, args=(proc,), daemon=True
        )
        self.child_reader.start()

        init_req = {
            "jsonrpc": "2.0",
            "id": "__standby_init__",
            "method": "initialize",
            "params": self.init_params
            if self.init_params is not None
            else {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcp-standby-proxy", "version": PROXY_VERSION},
            },
        }
        init_resp = self._forward_sync_locked(init_req, timeout=self.init_timeout)
        if "result" not in init_resp:
            self._kill_child_tree(reason="initialize failed")
            raise ChildInitializationError(init_resp)
        self.cache["initialize"] = init_resp["result"]
        self._save_cache()
        self._send_child_notification_locked(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        )
        self._write_state("running")
        return proc

    def _send_child_notification_locked(self, msg: dict[str, Any]) -> None:
        proc = self.child
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return
        try:
            proc.stdin.write(encode_message(msg, "jsonl"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self._log_error(f"child notification write failed for {self.server_id}: {exc}")

    def _forward_sync_locked(
        self, req: dict[str, Any], timeout: float | None = None
    ) -> dict[str, Any]:
        proc = self.child
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return {
                "jsonrpc": "2.0",
                "id": req.get("id"),
                "error": {"code": -32001, "message": "Child unavailable"},
            }
        wait_timeout = self.request_timeout if timeout is None else timeout
        client_id = req.get("id")
        self._request_sequence += 1
        child_id = f"__standby_request_{self._request_sequence}__"
        child_req = dict(req)
        child_req["id"] = child_id
        pending_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self.pending[child_id] = pending_queue
        try:
            proc.stdin.write(encode_message(child_req, "jsonl"))
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self.pending.pop(child_id, None)
            return {
                "jsonrpc": "2.0",
                "id": client_id,
                "error": {"code": -32002, "message": str(exc)},
            }
        self.child_lock.release()
        try:
            response = pending_queue.get(timeout=wait_timeout)
            response = dict(response)
            response["id"] = client_id
            return response
        except queue.Empty:
            with self.child_lock:
                self.pending.pop(child_id, None)
            return {
                "jsonrpc": "2.0",
                "id": client_id,
                "error": {"code": -32003, "message": "Child MCP timed out"},
            }
        finally:
            self.child_lock.acquire()

    def _watchdog_loop(self) -> None:
        while not self.stop_event.wait(self.poll_interval):
            if self.priority == "always_on" or self.idle_seconds <= 0:
                continue
            with self.child_lock:
                if (
                    self.child is not None
                    and self.in_flight == 0
                    and (time.monotonic() - self.last_activity) >= self.idle_seconds
                ):
                    self._kill_child_tree(reason="idle")

    def handle_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params")
        params_for_child = dict(params) if isinstance(params, dict) else params
        force_live = bool(params.get("_refresh")) if isinstance(params, dict) else False
        if isinstance(params_for_child, dict):
            params_for_child.pop("_refresh", None)
        if method == "initialize":
            self.init_params = params_for_child

        if msg_id is None:
            if method == "notifications/initialized":
                with self.child_lock:
                    proc = self.child
                if proc is not None and proc.poll() is None:
                    with self.child_lock:
                        self._send_child_notification_locked(msg)
            return

        if method == "ping":
            self._send_to_client({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return

        if (
            self.priority == "ondemand"
            and not force_live
            and method in DISCOVERY_METHODS
            and method in self.cache
        ):
            with self.child_lock:
                proc = self.child
            if proc is not None and proc.poll() is None:
                status = "running"
            elif self.last_sleep_utc:
                status = "sleeping"
            else:
                status = "standby"
            self._write_state(status)
            self._send_to_client(
                {"jsonrpc": "2.0", "id": msg_id, "result": self.cache[method]}
            )
            return

        response: dict[str, Any]
        with self.child_lock:
            self.in_flight += 1
            self.last_activity = time.monotonic()
            try:
                proc = self.child
                was_live = proc is not None and proc.poll() is None
                if method == "initialize" and was_live and not force_live:
                    if "initialize" in self.cache:
                        response = {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": self.cache["initialize"],
                        }
                    else:
                        response = {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {
                                "code": -32600,
                                "message": "Child is already initialized",
                            },
                        }
                else:
                    if force_live and was_live:
                        self._kill_child_tree(reason="refresh")
                    try:
                        self._ensure_child_locked()
                    except ChildInitializationError as exc:
                        response = dict(exc.response)
                        response["id"] = msg_id
                    except OSError as exc:
                        response = {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {"code": -32001, "message": str(exc)},
                        }
                    else:
                        if method == "initialize":
                            response = {
                                "jsonrpc": "2.0",
                                "id": msg_id,
                                "result": self.cache["initialize"],
                            }
                        else:
                            child_msg = dict(msg)
                            if "params" in msg:
                                child_msg["params"] = params_for_child
                            response = self._forward_sync_locked(child_msg)
                            if method in DISCOVERY_METHODS and "result" in response:
                                self.cache[method] = response["result"]
                                self._save_cache()
            finally:
                self.last_activity = time.monotonic()
                self.in_flight -= 1
        self._send_to_client(response)

    def serve(self) -> None:
        in_stream = self._in_stream if self._in_stream is not None else sys.stdin.buffer
        self._write_state("standby")
        if self.priority == "always_on":
            with self.child_lock:
                try:
                    self._ensure_child_locked()
                except ChildInitializationError as exc:
                    self._log_error(
                        f"always-on child initialize failed for {self.server_id}: "
                        f"{exc.response.get('error', {})}"
                    )
                except OSError as exc:
                    self._log_error(f"always-on child could not start for {self.server_id}: {exc}")
        self.watchdog = threading.Thread(target=self._watchdog_loop, daemon=True)
        self.watchdog.start()
        try:
            while not self.stop_event.is_set():
                try:
                    msg, mode = read_framed_message(in_stream)
                except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
                    self._send_to_client(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error"},
                        }
                    )
                    break
                if msg is None:
                    break
                if mode:
                    self.client_mode = mode
                self.handle_message(msg)
        finally:
            self.stop_event.set()
            self._kill_child_tree(reason="eof")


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
        rows.append(
            {
                "server": sid,
                "priority": scfg.get("priority", "ondemand"),
                "idle_seconds": scfg.get(
                    "idle_seconds",
                    cfg.get("default_idle_seconds", DEFAULT_IDLE_SECONDS),
                ),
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
