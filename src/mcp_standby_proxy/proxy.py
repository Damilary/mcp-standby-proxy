"""Priority-tiered MCP stdio standby and idle-sleep proxy.

Keeps client MCP stdio channels open in lightweight Python standby without
spawning heavyweight child processes until a non-cached request arrives, caches
discovery metadata (initialize, tools/list, resources/list, prompts/list), and
reaps idle on-demand child trees after configurable inactivity (default 240s).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO, TextIO

DEFAULT_CONFIG_ENV = "MCP_STANDBY_CONFIG"
DEFAULT_HOME_ENV = "MCP_STANDBY_HOME"
DEFAULT_IDLE_SECONDS = 240
DISCOVERY_METHODS = ("initialize", "tools/list", "resources/list", "prompts/list")
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
PROXY_VERSION = "0.1.0"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
        raise ValueError(f"config must be a JSON object: {path}")
    servers = data.get("servers")
    if servers is not None and not isinstance(servers, dict):
        raise ValueError(f"config 'servers' must be a JSON object: {path}")
    return data


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_framed_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str | None]:
    """Read either newline-delimited JSON or LSP Content-Length JSON-RPC."""
    while True:
        raw = stream.readline()
        if not raw:
            return None, None
        text = raw.decode("utf-8", errors="replace")
        stripped = text.strip()
        if not stripped:
            continue
        if text.lower().startswith("content-length:"):
            length = int(stripped.split(":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            if not body or len(body) < length:
                return None, None
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped), "jsonl"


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
        if not SAFE_ID.fullmatch(server_id):
            raise ValueError(f"invalid server id: {server_id!r}")
        self.server_id = server_id
        self.cfg = server_cfg
        self.priority = server_cfg.get("priority", "ondemand")
        self.idle_seconds = float(server_cfg.get("idle_seconds", DEFAULT_IDLE_SECONDS))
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
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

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
        self.in_flight = 0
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
        _atomic_write_json(self.cache_path, self.cache)

    def _write_state(self, status: str) -> None:
        data = {
            "server_id": self.server_id,
            "priority": self.priority,
            "idle_seconds": self.idle_seconds,
            "status": status,
            "pid": self.child.pid if self.child and self.child.poll() is None else None,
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
            sandbox_dir = self.sandbox_root / self.server_id
            (sandbox_dir / ".config").mkdir(parents=True, exist_ok=True)
            (sandbox_dir / ".cache").mkdir(parents=True, exist_ok=True)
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
                            try:
                                os.killpg(os.getpgid(pid), signal.SIGKILL)
                            except ProcessLookupError:
                                proc.kill()
                            proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            for req_id, q in list(self.pending.items()):
                q.put(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": f"Child stopped ({reason})"},
                    }
                )
            self.pending.clear()
            self.last_sleep_utc = utc_now()
            self._write_state("sleeping" if reason == "idle" else "stopped")

    def _child_reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            while not self.stop_event.is_set() and proc.stdout is not None:
                msg, _ = read_framed_message(proc.stdout)
                if msg is None:
                    break
                msg_id = msg.get("id")
                with self.child_lock:
                    q = self.pending.pop(msg_id, None) if msg_id is not None else None
                if q is not None:
                    q.put(msg)
                elif msg_id is None:
                    self._send_to_client(msg)
        except Exception:
            pass

    def _ensure_child_locked(self) -> subprocess.Popen[bytes]:
        if self.child is not None and self.child.poll() is None:
            return self.child
        cmd = [str(self.cfg["command"]), *(str(a) for a in self.cfg.get("args", []))]
        if os.name == "nt" and cmd[0].lower().endswith((".cmd", ".bat")):
            shell_cmd = subprocess.list2cmdline(cmd)
            cmd = ["cmd.exe", "/d", "/s", "/c", f'"{shell_cmd}"']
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

        # Perform internal MCP initialize handshake when waking lazily.
        init_req = {
            "jsonrpc": "2.0",
            "id": "__standby_init__",
            "method": "initialize",
            "params": self.init_params
            or {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcp-standby-proxy", "version": PROXY_VERSION},
            },
        }
        init_resp = self._forward_sync_locked(init_req, timeout=self.init_timeout)
        if "result" in init_resp:
            self.cache["initialize"] = init_resp["result"]
            self._save_cache()
        self._send_child_notification_locked(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        )
        self._write_state("running")
        return proc

    def _send_child_notification_locked(self, msg: dict[str, Any]) -> None:
        if self.child and self.child.poll() is None and self.child.stdin:
            self.child.stdin.write(encode_message(msg, "jsonl"))
            self.child.stdin.flush()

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
        req_id = req["id"]
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self.pending[req_id] = q
        try:
            proc.stdin.write(encode_message(req, "jsonl"))
            proc.stdin.flush()
        except OSError as exc:
            self.pending.pop(req_id, None)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": str(exc)},
            }
        self.child_lock.release()
        try:
            return q.get(timeout=wait_timeout)
        except queue.Empty:
            with self.child_lock:
                self.pending.pop(req_id, None)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32003, "message": "Child MCP timed out"},
            }
        finally:
            self.child_lock.acquire()

    def _watchdog_loop(self) -> None:
        while not self.stop_event.wait(self.poll_interval):
            if self.priority == "always_on" or self.idle_seconds <= 0:
                continue
            with self.child_lock:
                if self.child is not None and self.in_flight == 0:
                    if (time.monotonic() - self.last_activity) >= self.idle_seconds:
                        self._kill_child_tree(reason="idle")

    def handle_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        msg_id = msg.get("id")
        if method == "initialize":
            self.init_params = msg.get("params") or self.init_params

        if msg_id is None:
            if (
                method == "notifications/initialized"
                and self.child is not None
                and self.child.poll() is None
            ):
                with self.child_lock:
                    self._send_child_notification_locked(msg)
            return

        if method == "ping":
            self._send_to_client({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            return

        force_live = bool((msg.get("params") or {}).get("_refresh"))
        if (
            self.priority == "ondemand"
            and not force_live
            and method in DISCOVERY_METHODS
            and method in self.cache
        ):
            if self.child is not None and self.child.poll() is None:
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

        with self.child_lock:
            self.in_flight += 1
            self.last_activity = time.monotonic()
            try:
                was_cold = self.child is None or self.child.poll() is not None
                self._ensure_child_locked()
                if method == "initialize" and was_cold and "initialize" in self.cache:
                    resp: dict[str, Any] = {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": self.cache["initialize"],
                    }
                else:
                    resp = self._forward_sync_locked(msg)
                    if method in DISCOVERY_METHODS and "result" in resp:
                        self.cache[method] = resp["result"]
                        self._save_cache()
            finally:
                self.last_activity = time.monotonic()
                self.in_flight -= 1
        self._send_to_client(resp)

    def serve(self) -> None:
        in_stream = self._in_stream if self._in_stream is not None else sys.stdin.buffer
        self._write_state("standby")
        if self.priority == "always_on":
            with self.child_lock:
                self._ensure_child_locked()
        self.watchdog = threading.Thread(target=self._watchdog_loop, daemon=True)
        self.watchdog.start()
        try:
            while not self.stop_event.is_set():
                msg, mode = read_framed_message(in_stream)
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
        rows.append(
            {
                "server": sid,
                "priority": scfg.get("priority", "ondemand"),
                "idle_seconds": scfg.get(
                    "idle_seconds",
                    cfg.get("default_idle_seconds", DEFAULT_IDLE_SECONDS),
                ),
                "status": st.get("status"),
                "pid": st.get("pid"),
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
        parser.error(f"unknown server id {args.server!r} in {config_path}")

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


if __name__ == "__main__":
    raise SystemExit(main())
