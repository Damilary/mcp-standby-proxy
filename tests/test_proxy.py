"""End-to-end and unit tests for mcp-standby-proxy."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if (
    os.environ.get("MCP_STANDBY_TEST_SRC") == "1"
    and SRC_DIR.is_dir()
    and str(SRC_DIR) not in sys.path
):
    sys.path.insert(0, str(SRC_DIR))

from mcp_standby_proxy import (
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
from mcp_standby_proxy.proxy import _pid_is_running, _windows_cmd_command_line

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
        params = msg.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        if name == "slow":
            time.sleep(2.0)
        payload = {
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "params": params,
            "args": sys.argv[1:],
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


def send_lsp_rpc(proc: subprocess.Popen[bytes], req: dict[str, object]) -> dict[str, object]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(encode_message(req, "lsp"))
    proc.stdin.flush()
    response, mode = read_framed_message(proc.stdout)
    if response is None:
        stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        raise AssertionError(f"proxy closed LSP stdout unexpectedly; stderr={stderr!r}")
    if mode != "lsp":
        raise AssertionError(f"expected LSP response, got {mode!r}")
    return response


def pid_is_running(pid: int) -> bool:
    if os.name == "nt":
        return _pid_is_running(pid)
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            return stat_path.read_text().split()[2] != "Z"
        except (OSError, IndexError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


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
        "import os, sys; "
        f"sys.path.insert(0, {str(SRC_DIR)!r}) if os.environ.get('MCP_STANDBY_TEST_SRC') == '1' else None; "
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
                    "idle_seconds": 0.6,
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
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
                proc.wait(timeout=5)
            finally:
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
            "cOnTeNt-TyPe: application/vscode-jsonrpc; charset=utf-8\r\n"
            f"content-length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
        parsed_hdr, mode_hdr = read_framed_message(io.BytesIO(with_extra_hdr))
        self.assertEqual(mode_hdr, "lsp")
        self.assertEqual(parsed_hdr, msg)

        truncated = f"Content-Length: {len(body) + 10}\r\n\r\n".encode("ascii") + body
        with self.assertRaises(ValueError):
            read_framed_message(io.BytesIO(truncated))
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
        self.assertIn("mcp-standby-proxy 0.2.0", ver.stdout)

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

    @unittest.skipUnless(os.name == "nt", "requires Windows process handles")
    def test_windows_pid_liveness_does_not_stop_child(self) -> None:
        proc = subprocess.Popen([PY, "-c", "import time; time.sleep(30)"])
        try:
            self.assertTrue(_pid_is_running(proc.pid))
            self.assertIsNone(proc.poll())
        finally:
            close_proc(proc)
        self.assertFalse(_pid_is_running(proc.pid))

    def test_windows_cmd_command_line_quotes_paths_and_args_with_spaces(self) -> None:
        command = _windows_cmd_command_line(
            [
                r"C:\Program Files\Node\npx.cmd",
                "-y",
                "@scope/server with spaces",
                r"C:\Build Space\Workspace\A Workspace",
            ],
            r"C:\Windows\System32\cmd.exe",
        )
        self.assertIsInstance(command, str)
        self.assertTrue(command.startswith(r'C:\Windows\System32\cmd.exe /d /s /c "'))
        self.assertIn(r'"C:\Program Files\Node\npx.cmd"', command)
        self.assertIn(r'"@scope/server with spaces"', command)
        self.assertIn(r'"C:\Build Space\Workspace\A Workspace"', command)
        self.assertNotIn(chr(92) + chr(34), command)

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd.exe")
    def test_windows_cmd_integration_with_spaced_shim_and_arguments(self) -> None:
        spaced = self.base / "directory with spaces"
        spaced.mkdir()
        child = spaced / "child server.py"
        child.write_text(
            "import json,sys\n"
            "for line in sys.stdin:\n"
            " msg=json.loads(line); mid=msg.get('id'); method=msg.get('method')\n"
            " if mid is None: continue\n"
            " result={'serverInfo':{'name':'windows shim'}} if method=='initialize' else "
            "{'content':[{'type':'text','text':json.dumps({'args':sys.argv[1:]})}]}\n"
            " print(json.dumps({'jsonrpc':'2.0','id':mid,'result':result}),flush=True)\n",
            encoding="utf-8",
        )
        shim = spaced / "node shim.cmd"
        shim.write_text(
            "@echo off\r\n"
            f'"{sys.executable}" "{child}" %*\r\n',
            encoding="utf-8",
        )
        config = {
            "servers": {
                "windows-shim": {
                    "priority": "ondemand",
                    "idle_seconds": 30,
                    "command": str(shim),
                    "args": ["argument with spaces"],
                }
            }
        }
        cfg_path = self.base / "windows config.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        proc = spawn_proxy("windows-shim", cfg_path, self.home_dir, idle_override=30)
        try:
            response = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "echo"},
                },
            )
            payload = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(payload["args"], ["argument with spaces"])
        finally:
            close_proc(proc)

    def test_in_flight_request_prevents_idle_reap(self) -> None:
        state_path = self.home_dir / "state" / "svc-9.state.json"
        proc = spawn_proxy("svc-9", self.cfg_path, self.home_dir, idle_override=0.3)
        result: dict[str, object] = {}

        def do_slow_call() -> None:
            result.update(
                send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 90,
                        "method": "tools/call",
                        "params": {"name": "slow"},
                    },
                )
            )

        worker = threading.Thread(target=do_slow_call)
        try:
            worker.start()
            wait_for_state(state_path, lambda state: state.get("status") == "running")
            time.sleep(0.45)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "running")
            self.assertIsNotNone(state["pid"])
            worker.join(timeout=4)
            self.assertFalse(worker.is_alive())
            self.assertIn("result", result)
            slept = wait_for_state(
                state_path,
                lambda current: current.get("status") == "sleeping",
                timeout=4,
            )
            self.assertIsNone(slept["pid"])
        finally:
            if worker.is_alive():
                worker.join(timeout=1)
            close_proc(proc)

    def test_child_reader_noise_crash_fails_pending_call_fast(self) -> None:
        script = self.base / "noisy child.py"
        script.write_text(
            "import json,os,sys\n"
            "for line in sys.stdin:\n"
            " msg=json.loads(line); mid=msg.get('id'); method=msg.get('method')\n"
            " if mid is None: continue\n"
            " if method=='initialize': result={'serverInfo':{'name':'noisy'}}; "
            " print(json.dumps({'jsonrpc':'2.0','id':mid,'result':result}),flush=True)\n"
            " else: print('not-json noise',flush=True); os._exit(3)\n",
            encoding="utf-8",
        )
        config = {
            "servers": {
                "noisy": {
                    "priority": "ondemand",
                    "idle_seconds": 30,
                    "command": PY,
                    "args": ["-I", "-B", str(script)],
                }
            }
        }
        cfg_path = self.base / "noisy.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        proc = spawn_proxy("noisy", cfg_path, self.home_dir, request_timeout=15)
        try:
            started = time.monotonic()
            response = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "tools/call",
                    "params": {"name": "crash"},
                },
            )
            elapsed = time.monotonic() - started
            self.assertEqual(response["error"]["code"], -32000)
            # Leave room for cold process launch on busy CI hosts, but assert that
            # this is not the request timeout path (15 seconds).
            self.assertLess(elapsed, 10.0)
            self.assertIn("child reader failed", proc.stderr.readline().decode("utf-8"))
        finally:
            close_proc(proc)

    def test_failed_initialize_returns_error_and_never_marks_running(self) -> None:
        script = self.base / "failed initialize.py"
        calls = self.base / "initialize calls.txt"
        script.write_text(
            "import json,sys\n"
            f"calls={str(calls)!r}\n"
            "for line in sys.stdin:\n"
            " msg=json.loads(line); method=msg.get('method'); mid=msg.get('id')\n"
            " with open(calls,'a',encoding='utf-8') as out: out.write(str(method)+'\\n')\n"
            " if mid is None: continue\n"
            " print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{'code':-32603,'message':'initialization rejected'}}),flush=True)\n",
            encoding="utf-8",
        )
        config = {
            "servers": {
                "init-fail": {
                    "priority": "ondemand",
                    "idle_seconds": 30,
                    "command": PY,
                    "args": ["-I", "-B", str(script)],
                }
            }
        }
        cfg_path = self.base / "init-fail.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        state_path = self.home_dir / "state" / "init-fail.state.json"
        proc = spawn_proxy("init-fail", cfg_path, self.home_dir)
        try:
            response = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 92,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05"},
                },
            )
            self.assertEqual(response["id"], 92)
            self.assertEqual(response["error"]["code"], -32603)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "stopped")
            self.assertEqual(calls.read_text(encoding="utf-8").splitlines(), ["initialize"])
        finally:
            close_proc(proc)

    def test_child_initiated_request_is_rejected_and_ids_are_remapped(self) -> None:
        script = self.base / "server initiated.py"
        script.write_text(
            "import json,sys\n"
            "for line in sys.stdin:\n"
            " msg=json.loads(line); method=msg.get('method'); mid=msg.get('id')\n"
            " if mid is None: continue\n"
            " if method=='initialize': result={'serverInfo':{'name':'initiator'}}\n"
            " elif method=='tools/call':\n"
            "  print(json.dumps({'jsonrpc':'2.0','id':mid,'method':'sampling/createMessage','params':{}}),flush=True)\n"
            "  child_response=json.loads(sys.stdin.readline())\n"
            "  result={'content':[{'type':'text','text':json.dumps({'child_error':child_response.get('error',{}).get('code')})}]}\n"
            " else: result={}\n"
            " print(json.dumps({'jsonrpc':'2.0','id':mid,'result':result}),flush=True)\n",
            encoding="utf-8",
        )
        config = {
            "servers": {
                "initiator": {
                    "priority": "ondemand",
                    "idle_seconds": 30,
                    "command": PY,
                    "args": ["-I", "-B", str(script)],
                }
            }
        }
        cfg_path = self.base / "initiator.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        proc = spawn_proxy("initiator", cfg_path, self.home_dir)
        try:
            response = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": "__standby_init__",
                    "method": "tools/call",
                    "params": {"name": "echo"},
                },
            )
            self.assertEqual(response["id"], "__standby_init__")
            payload = json.loads(response["result"]["content"][0]["text"])
            self.assertEqual(payload["child_error"], -32601)
        finally:
            close_proc(proc)

    def test_lsp_content_length_end_to_end_and_invalid_lengths(self) -> None:
        proc = spawn_proxy("svc-10", self.cfg_path, self.home_dir)
        try:
            response = send_lsp_rpc(
                proc,
                {"jsonrpc": "2.0", "id": 100, "method": "ping"},
            )
            self.assertEqual(response, {"jsonrpc": "2.0", "id": 100, "result": {}})
            child_response = send_lsp_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 101,
                    "method": "tools/call",
                    "params": {"name": "echo_info", "arguments": {}},
                },
            )
            child_payload = json.loads(
                child_response["result"]["content"][0]["text"]
            )
            self.assertEqual(child_response["id"], 101)
            self.assertEqual(child_payload["params"]["name"], "echo_info")
        finally:
            close_proc(proc)

        for frame in (
            b"Content-Length: -1\r\n\r\n",
            b"Content-Length: nope\r\n\r\n",
            b"Content-Type: application/json\r\n\r\n",
            f"Content-Length: {16 * 1024 * 1024 + 1}\r\n\r\n".encode(),
        ):
            with self.subTest(frame=frame[:50]), self.assertRaises(ValueError):
                read_framed_message(io.BytesIO(frame))

        # Invalid non-object JSON passed to serve is returned as a JSON-RPC parse error.
        bad_proc = spawn_proxy("svc-11", self.cfg_path, self.home_dir)
        try:
            assert bad_proc.stdin is not None and bad_proc.stdout is not None
            bad_proc.stdin.write(b"[]\n")
            bad_proc.stdin.flush()
            response_line = bad_proc.stdout.readline()
            response = json.loads(response_line)
            self.assertEqual(response["error"]["code"], -32700)
        finally:
            close_proc(bad_proc)

    def test_refresh_is_stripped_and_non_dict_params_do_not_crash(self) -> None:
        proc = spawn_proxy("svc-12", self.cfg_path, self.home_dir, idle_override=30)
        try:
            refreshed = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 120,
                    "method": "tools/call",
                    "params": {"name": "echo", "_refresh": True, "value": 1},
                },
            )
            params = json.loads(refreshed["result"]["content"][0]["text"])["params"]
            self.assertEqual(params, {"name": "echo", "value": 1})

            non_dict = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 121,
                    "method": "tools/call",
                    "params": ["not", "an", "object"],
                },
            )
            params = json.loads(non_dict["result"]["content"][0]["text"])["params"]
            self.assertEqual(params, ["not", "an", "object"])
        finally:
            close_proc(proc)

    @unittest.skipIf(os.name == "nt", "POSIX file mode assertions only")
    def test_state_cache_and_sandbox_directories_use_private_permissions(self) -> None:
        proxy = StandbyProxy(
            "private-mode",
            {"command": PY, "sandbox_home": True},
            cache_dir=self.home_dir / "cache",
            state_dir=self.home_dir / "state",
            sandbox_root=self.home_dir / "sandboxes",
        )
        proxy._write_state("standby")
        proxy._save_cache()
        proxy._build_child_env()
        for directory in (
            self.home_dir / "cache",
            self.home_dir / "state",
            self.home_dir / "sandboxes",
            self.home_dir / "sandboxes" / "private-mode",
            self.home_dir / "sandboxes" / "private-mode" / ".config",
            self.home_dir / "sandboxes" / "private-mode" / ".cache",
        ):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        for file_path in (proxy.cache_path, proxy.state_path):
            self.assertEqual(file_path.stat().st_mode & 0o777, 0o600)

    def test_invalid_config_values_and_windows_reserved_server_ids(self) -> None:
        base = {"command": PY, "args": [], "priority": "ondemand", "idle_seconds": 10}
        invalid_servers = [
            {**base, "priority": "sometimes"},
            {**base, "args": "not a list"},
            {**base, "args": ["valid", 3]},
            {**base, "idle_seconds": True},
            {**base, "idle_seconds": 0},
            {**base, "idle_seconds": -1},
        ]
        for server_cfg in invalid_servers:
            cfg_path = self.base / f"invalid-{len(list(self.base.glob('invalid-*.json')))}.json"
            cfg_path.write_text(json.dumps({"servers": {"service": server_cfg}}), encoding="utf-8")
            with self.subTest(server_cfg=server_cfg), self.assertRaises((ValueError, TypeError)):
                load_config(cfg_path)

        for server_id in (
            "CON", "con", "PRN", "AUX", "NUL", "COM1", "COM9",
            "LPT1", "lpt9", "CON.txt", "name.",
        ):
            with self.subTest(server_id=server_id), self.assertRaises(ValueError):
                StandbyProxy(
                        server_id,
                        {"command": PY},
                        cache_dir=self.home_dir / "cache",
                        state_dir=self.home_dir / "state",
                    )

    def test_corrupt_cache_recovers_on_next_successful_initialize(self) -> None:
        cache_path = self.home_dir / "cache" / "svc-13.json"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text("{broken", encoding="utf-8")
        proc = spawn_proxy("svc-13", self.cfg_path, self.home_dir)
        try:
            response = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 130,
                    "method": "tools/call",
                    "params": {"name": "echo"},
                },
            )
            self.assertIn("result", response)
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertIn("initialize", cache)
        finally:
            close_proc(proc)

    def test_grandchild_process_tree_is_reaped(self) -> None:
        script = self.base / "grandchild parent.py"
        script.write_text(
            "import json,subprocess,sys,time\n"
            "grandchild=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
            "for line in sys.stdin:\n"
            " msg=json.loads(line); mid=msg.get('id'); method=msg.get('method')\n"
            " if mid is None: continue\n"
            " result={'serverInfo':{'name':'tree'}} if method=='initialize' else "
            "{'content':[{'type':'text','text':str(grandchild.pid)}]}\n"
            " print(json.dumps({'jsonrpc':'2.0','id':mid,'result':result}),flush=True)\n",
            encoding="utf-8",
        )
        config = {
            "servers": {
                "tree": {
                    "priority": "ondemand",
                    "idle_seconds": 0.3,
                    "command": PY,
                    "args": ["-I", "-B", str(script)],
                }
            }
        }
        cfg_path = self.base / "tree.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        proc = spawn_proxy("tree", cfg_path, self.home_dir, idle_override=0.3)
        try:
            response = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 140,
                    "method": "tools/call",
                    "params": {"name": "tree"},
                },
            )
            grandchild_pid = int(response["result"]["content"][0]["text"])
            wait_for_state(
                self.home_dir / "state" / "tree.state.json",
                lambda current: current.get("status") == "sleeping",
                timeout=6,
            )
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and pid_is_running(grandchild_pid):
                time.sleep(0.05)
            self.assertFalse(pid_is_running(grandchild_pid))
        finally:
            close_proc(proc)

    def test_installed_console_script_smoke_and_real_roundtrip(self) -> None:
        script_path = shutil.which("mcp-standby-proxy")
        if not script_path:
            self.skipTest("installed console script is not available in this environment")

        for args in (["--version"], ["--help"]):
            completed = subprocess.run(
                [script_path, *args],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(completed.stdout.strip())

        cli_script = self.base / "console child.py"
        cli_script.write_text(
            "import json,sys\n"
            "for line in sys.stdin:\n"
            " msg=json.loads(line); mid=msg.get('id'); method=msg.get('method')\n"
            " if mid is None: continue\n"
            " result={'serverInfo':{'name':'installed wheel'}} if method=='initialize' else "
            "{'content':[{'type':'text','text':'wheel-roundtrip-ok'}]}\n"
            " print(json.dumps({'jsonrpc':'2.0','id':mid,'result':result}),flush=True)\n",
            encoding="utf-8",
        )
        config = {
            "servers": {
                "console": {
                    "priority": "ondemand",
                    "idle_seconds": 30,
                    "command": PY,
                    "args": ["-I", "-B", str(cli_script)],
                }
            }
        }
        cfg_path = self.base / "console.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        env = os.environ.copy()
        env[DEFAULT_CONFIG_ENV] = str(cfg_path)
        env[DEFAULT_HOME_ENV] = str(self.home_dir)
        status = subprocess.run(
            [script_path, "--status"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(json.loads(status.stdout)["total"], 1)

        proc = subprocess.Popen(
            [
                script_path,
                "--server",
                "console",
                "--config",
                str(cfg_path),
                "--home",
                str(self.home_dir),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            response = send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 150,
                    "method": "tools/call",
                    "params": {"name": "echo"},
                },
            )
            self.assertEqual(
                response["result"]["content"][0]["text"],
                "wheel-roundtrip-ok",
            )
        finally:
            close_proc(proc)

    def test_repo_hygiene_check_passes(self) -> None:
        checker = REPO_ROOT / "scripts" / "check_repo.py"
        if not checker.is_file():
            self.skipTest("scripts/check_repo.py not present outside source checkout")
        result = subprocess.run(
            [PY, str(checker)],
            check=False,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
