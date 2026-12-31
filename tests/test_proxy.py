"""End-to-end and unit tests for mcp-standby-proxy."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mcp_standby_proxy import (  # noqa: E402
    DEFAULT_CONFIG_ENV,
    DEFAULT_HOME_ENV,
    StandbyProxy,
    default_config_path,
    default_home_dir,
    encode_message,
    load_config,
    print_status,
    read_framed_message,
)

PY = sys.executable

DUMMY_MCP = r"""
import json, os, sys, time

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if mid is None:
        continue
    if method == "initialize":
        res = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": {"name": "dummy", "pid": os.getpid()},
        }
    elif method == "tools/list":
        res = {
            "tools": [
                {
                    "name": "echo_info",
                    "description": "Return child pid and selected env values",
                    "inputSchema": {"type": "object"},
                }
            ]
        }
    elif method == "resources/list":
        res = {"resources": [{"uri": "mem://example", "name": "example"}]}
    elif method == "prompts/list":
        res = {"prompts": [{"name": "summary", "description": "Summary prompt"}]}
    elif method == "tools/call":
        name = (msg.get("params") or {}).get("name")
        if name == "slow":
            time.sleep(2.0)
        payload = {
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "env": {
                "HOME": os.environ.get("HOME"),
                "USERPROFILE": os.environ.get("USERPROFILE"),
                "XDG_CONFIG_HOME": os.environ.get("XDG_CONFIG_HOME"),
                "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME"),
                "CUSTOM_FLAG": os.environ.get("CUSTOM_FLAG"),
            },
        }
        res = {"content": [{"type": "text", "text": json.dumps(payload)}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\n")
    sys.stdout.flush()
"""


def send_rpc(proc: subprocess.Popen[bytes], req: dict[str, object]) -> dict[str, object]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
    proc.stdin.flush()
    line = proc.stdout.readline().decode("utf-8").strip()
    if not line:
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        raise AssertionError(f"proxy closed stdout unexpectedly; stderr={stderr!r}")
    return json.loads(line)


def wait_for_state(
    state_path: Path, predicate, *, timeout: float = 6.0, interval: float = 0.05
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    last: dict[str, object] = {}
    while time.monotonic() < deadline:
        if state_path.is_file():
            try:
                last = json.loads(state_path.read_text(encoding="utf-8"))
                if predicate(last):
                    return last
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for state in {state_path}; last={last!r}")


def close_proc(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def spawn_proxy(
    server_id: str,
    cfg_path: Path,
    home_dir: Path,
    *,
    idle_override: float | None = None,
    poll_interval: float = 0.05,
    request_timeout: float = 10.0,
) -> subprocess.Popen[bytes]:
    override_stmt = "" if idle_override is None else f"scfg['idle_seconds'] = {idle_override!r}; "
    runner = (
        "import sys; "
        f"sys.path.insert(0, {str(SRC_DIR)!r}); "
        "from pathlib import Path; "
        "from mcp_standby_proxy import StandbyProxy, load_config; "
        f"scfg = dict(load_config({str(cfg_path)!r})['servers'][{server_id!r}]); "
        f"{override_stmt}"
        f"home = Path({str(home_dir)!r}); "
        "StandbyProxy("
        f"{server_id!r}, scfg, "
        "cache_dir=home / 'cache', "
        "state_dir=home / 'state', "
        "sandbox_root=home / 'sandboxes', "
        f"poll_interval={poll_interval!r}, "
        f"request_timeout={request_timeout!r}"
        ").serve()"
    )
    return subprocess.Popen(
        [PY, "-I", "-B", "-c", runner],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class McpStandbyProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home_dir = self.base / "home"
        self.dummy_path = self.base / "dummy_mcp.py"
        self.dummy_path.write_text(DUMMY_MCP, encoding="utf-8")
        self.cfg_path = self.base / "mcp-standby.json"
        self.cfg = {
            "schema_version": 1,
            "default_idle_seconds": 240,
            "servers": {
                f"svc-{i}": {
                    "priority": "always_on" if i == 0 else "ondemand",
                    "idle_seconds": 0 if i == 0 else 0.6,
                    "sandbox_home": i == 2,
                    "command": PY,
                    "args": ["-I", "-B", str(self.dummy_path)],
                    "env": {"CUSTOM_FLAG": "enabled"} if i == 2 else {},
                }
                for i in range(200)
            },
        }
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_200_server_registry_loads_fast_and_ondemand_sleeps_wakes(self) -> None:
        loaded = load_config(self.cfg_path)
        self.assertEqual(len(loaded["servers"]), 200)

        cache_dir = self.home_dir / "cache"
        state_path = self.home_dir / "state" / "svc-1.state.json"
        cache_dir.mkdir(parents=True)
        (cache_dir / "svc-1.json").write_text(
            json.dumps(
                {
                    "initialize": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "cached"},
                    },
                    "tools/list": {
                        "tools": [{"name": "echo_info", "description": "Cached tool"}]
                    },
                }
            ),
            encoding="utf-8",
        )

        proc = spawn_proxy("svc-1", self.cfg_path, self.home_dir, idle_override=0.6)
        try:
            init_r = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
            )
            self.assertEqual(init_r["result"]["serverInfo"]["name"], "cached")
            tools_r = send_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            self.assertEqual(tools_r["result"]["tools"][0]["name"], "echo_info")

            st = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st["wake_count"], 0)
            self.assertIsNone(st["pid"])

            call_1 = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "echo_info", "arguments": {}},
                },
            )
            call_1_payload = json.loads(call_1["result"]["content"][0]["text"])
            pid_1 = call_1_payload["pid"]
            ppid_1 = call_1_payload["ppid"]
            st_run = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_run["wake_count"], 1)
            # On Windows inside a venv, sys.executable is a redirector shim whose
            # child is the base interpreter, so the child's ppid matches proc.pid.
            self.assertIn(st_run["pid"], (pid_1, ppid_1))

            st_sleep = wait_for_state(
                state_path, lambda s: s.get("status") == "sleeping" and s.get("pid") is None
            )
            self.assertEqual(st_sleep["wake_count"], 1)

            call_2 = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "echo_info", "arguments": {}},
                },
            )
            pid_2 = json.loads(call_2["result"]["content"][0]["text"])["pid"]
            self.assertNotEqual(pid_1, pid_2)
            st_wake2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_wake2["wake_count"], 2)
        finally:
            close_proc(proc)

    def test_cold_discovery_populates_cache_and_refresh_bypasses_it(self) -> None:
        state_path = self.home_dir / "state" / "svc-3.state.json"
        cache_path = self.home_dir / "cache" / "svc-3.json"
        proc = spawn_proxy("svc-3", self.cfg_path, self.home_dir, idle_override=0.6)
        try:
            init_r = send_rpc(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(init_r["result"]["serverInfo"]["name"], "dummy")
            tools_r = send_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            self.assertEqual(tools_r["result"]["tools"][0]["name"], "echo_info")
            res_r = send_rpc(proc, {"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
            self.assertEqual(res_r["result"]["resources"][0]["name"], "example")
            prompts_r = send_rpc(proc, {"jsonrpc": "2.0", "id": 4, "method": "prompts/list"})
            self.assertEqual(prompts_r["result"]["prompts"][0]["name"], "summary")

            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(
                sorted(saved.keys()),
                ["initialize", "prompts/list", "resources/list", "tools/list"],
            )

            wait_for_state(state_path, lambda s: s.get("status") == "sleeping")

            # Cached discovery after sleep must not wake the child.
            cached_tools = send_rpc(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/list"})
            self.assertEqual(cached_tools["result"]["tools"][0]["name"], "echo_info")
            st_cached = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_cached["wake_count"], 1)

            # _refresh forces a live child wake.
            live_tools = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/list",
                    "params": {"_refresh": True},
                },
            )
            self.assertEqual(live_tools["result"]["tools"][0]["name"], "echo_info")
            st_refreshed = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_refreshed["wake_count"], 2)
        finally:
            close_proc(proc)

    def test_sandbox_home_redirects_env_variables(self) -> None:
        proc = spawn_proxy("svc-2", self.cfg_path, self.home_dir, idle_override=5.0)
        try:
            call_r = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "echo_info", "arguments": {}},
                },
            )
            payload = json.loads(call_r["result"]["content"][0]["text"])
            expected_root = self.home_dir / "sandboxes" / "svc-2"
            self.assertEqual(Path(payload["env"]["HOME"]), expected_root)
            self.assertEqual(Path(payload["env"]["USERPROFILE"]), expected_root)
            self.assertEqual(Path(payload["env"]["XDG_CONFIG_HOME"]), expected_root / ".config")
            self.assertEqual(Path(payload["env"]["XDG_CACHE_HOME"]), expected_root / ".cache")
            self.assertEqual(payload["env"]["CUSTOM_FLAG"], "enabled")
            self.assertTrue((expected_root / ".config").is_dir())
            self.assertTrue((expected_root / ".cache").is_dir())
        finally:
            close_proc(proc)

    def test_always_on_starts_immediately_and_survives_idle_window(self) -> None:
        state_path = self.home_dir / "state" / "svc-0.state.json"
        proc = spawn_proxy("svc-0", self.cfg_path, self.home_dir, idle_override=0.2)
        try:
            st_up = wait_for_state(
                state_path, lambda s: s.get("status") == "running" and s.get("pid") is not None
            )
            initial_pid = st_up["pid"]
            time.sleep(0.5)
            st_still_up = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_still_up["status"], "running")
            self.assertEqual(st_still_up["pid"], initial_pid)
            self.assertEqual(st_still_up["wake_count"], 1)
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            proc.wait(timeout=5)
            close_proc(proc)

        st_stopped = wait_for_state(
            state_path, lambda s: s.get("status") == "stopped" and s.get("pid") is None
        )
        self.assertEqual(st_stopped["wake_count"], 1)

    def test_eof_clean_shutdown_stops_child(self) -> None:
        state_path = self.home_dir / "state" / "svc-4.state.json"
        proc = spawn_proxy("svc-4", self.cfg_path, self.home_dir, idle_override=30.0)
        try:
            send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "echo_info", "arguments": {}},
                },
            )
            st_run = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_run["status"], "running")
            assert proc.stdin is not None
            proc.stdin.close()
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)
            st_stopped = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st_stopped["status"], "stopped")
            self.assertIsNone(st_stopped["pid"])
        finally:
            close_proc(proc)

    def test_ping_replies_without_waking_child(self) -> None:
        state_path = self.home_dir / "state" / "svc-5.state.json"
        proc = spawn_proxy("svc-5", self.cfg_path, self.home_dir)
        try:
            resp = send_rpc(proc, {"jsonrpc": "2.0", "id": 7, "method": "ping"})
            self.assertEqual(resp, {"jsonrpc": "2.0", "id": 7, "result": {}})
            st = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st["wake_count"], 0)
            self.assertIsNone(st["pid"])
        finally:
            close_proc(proc)

    def test_lsp_content_length_framing_roundtrip(self) -> None:
        msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        encoded = encode_message(msg, "lsp")
        self.assertTrue(encoded.startswith(b"Content-Length: "))
        parsed, mode = read_framed_message(io.BytesIO(encoded))
        self.assertEqual(mode, "lsp")
        self.assertEqual(parsed, msg)

        body = json.dumps(msg).encode("utf-8")
        with_extra_hdr = (
            f"Content-Length: {len(body)}\r\n"
            "Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n"
        ).encode("ascii") + body
        parsed_hdr, mode_hdr = read_framed_message(io.BytesIO(with_extra_hdr))
        self.assertEqual(mode_hdr, "lsp")
        self.assertEqual(parsed_hdr, msg)

        truncated = f"Content-Length: {len(body) + 10}\r\n\r\n".encode("ascii") + body
        self.assertEqual(read_framed_message(io.BytesIO(truncated)), (None, None))
        self.assertEqual(read_framed_message(io.BytesIO(b"")), (None, None))

        jsonl_encoded = encode_message(msg, "jsonl")
        self.assertTrue(jsonl_encoded.endswith(b"\n"))
        self.assertEqual(read_framed_message(io.BytesIO(jsonl_encoded)), (msg, "jsonl"))

    def test_invalid_server_ids_rejected(self) -> None:
        for bad_id in ("", ".", "..", "../escape", "a/b", "a b", "-leading", "a\\b"):
            with self.assertRaises(ValueError, msg=f"should reject {bad_id!r}"):
                StandbyProxy(
                    bad_id,
                    {"command": PY},
                    cache_dir=self.home_dir / "cache",
                    state_dir=self.home_dir / "state",
                )

    def test_env_var_config_and_home_resolution(self) -> None:
        custom_home = self.base / "custom-home"
        custom_cfg = self.base / "custom.json"
        with mock.patch.dict(
            os.environ,
            {DEFAULT_HOME_ENV: str(custom_home), DEFAULT_CONFIG_ENV: str(custom_cfg)},
            clear=False,
        ):
            self.assertEqual(default_home_dir(), custom_home)
            self.assertEqual(default_config_path(), custom_cfg)

        with mock.patch.dict(
            os.environ,
            {DEFAULT_HOME_ENV: str(custom_home)},
            clear=False,
        ):
            os.environ.pop(DEFAULT_CONFIG_ENV, None)
            self.assertEqual(default_config_path(), custom_home / "mcp-standby.json")

    def test_cli_status_and_version_flags(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC_DIR)
        env[DEFAULT_CONFIG_ENV] = str(self.cfg_path)
        env[DEFAULT_HOME_ENV] = str(self.home_dir)

        ver = subprocess.run(
            [PY, "-m", "mcp_standby_proxy", "--version"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertIn("mcp-standby-proxy 0.1.0", ver.stdout)

        st_run = subprocess.run(
            [PY, "-m", "mcp_standby_proxy", "--status"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        summary = json.loads(st_run.stdout)
        self.assertEqual(summary["total"], 200)
        self.assertEqual(summary["servers"][0]["priority"], "always_on")
        self.assertEqual(summary["servers"][0]["status"], "uninitialized")

    def test_print_status_handles_corrupt_state_file(self) -> None:
        state_dir = self.home_dir / "state"
        state_dir.mkdir(parents=True)
        (state_dir / "svc-0.state.json").write_text("{not json", encoding="utf-8")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            summary = print_status(self.cfg_path, home_dir=self.home_dir)
        self.assertEqual(summary["servers"][0]["status"], "unknown")

    def test_request_timeout_returns_jsonrpc_error(self) -> None:
        proc = spawn_proxy(
            "svc-6",
            self.cfg_path,
            self.home_dir,
            idle_override=30.0,
            request_timeout=0.3,
        )
        try:
            resp = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "slow", "arguments": {}},
                },
            )
            self.assertEqual(resp["id"], 9)
            self.assertEqual(resp["error"]["code"], -32003)
        finally:
            close_proc(proc)

    def test_repo_hygiene_check_passes(self) -> None:
        checker = REPO_ROOT / "scripts" / "check_repo.py"
        if not checker.is_file():
            self.skipTest("scripts/check_repo.py not present outside source checkout")
        result = subprocess.run(
            [PY, str(checker)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
