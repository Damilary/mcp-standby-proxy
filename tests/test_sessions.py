"""Black-box session/transport checks using only a synthetic child."""
from __future__ import annotations

import io
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import BinaryIO, cast

from test_proxy import PY, close_proc, spawn_proxy, wait_for_state

from mcp_standby_proxy import encode_message, load_config, read_framed_message
from mcp_standby_proxy.proxy import MAX_FRAME_BYTES
from mcp_standby_proxy.session import MAX_PENDING, IdlePolicy, ReplayContext, WarmState

CHILD = '''
import json, os, subprocess, sys
log = sys.argv[1]
slow = None
count = 0

def send(**msg):
    print(json.dumps(dict(jsonrpc="2.0", **msg)), flush=True)

for line in sys.stdin:
    req = json.loads(line)
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(req) + "\\n")
    m, i, p = req.get("method"), req.get("id"), req.get("params", {})
    if m == "initialize":
        send(id=i, result={"protocolVersion":"2024-11-05", "capabilities":{"logging":{}},
                           "serverInfo":{"name":"fixture","version":"1"}})
    elif m == "slow":
        slow = i
    elif m == "hold":
        pass
    elif m == "exit_with_stdout_open":
        subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(3)"],
                         stdin=subprocess.DEVNULL)
        os._exit(1)
    elif m == "logging/setLevel":
        send(method="notifications/message", params={"level":"info","data":"configured"})
        send(id=i, result={})
    elif m == "notifications/cancelled" and p.get("requestId") == slow:
        send(id=slow, error={"code":-32800,"message":"Cancelled"})
        slow = None
    elif m == "fast":
        send(id=i, result={"fast":True})
        if slow is not None:
            send(id=slow, result={"slow":True})
            slow = None
    elif m == "emit":
        send(method="notifications/progress", params={"progressToken":"wrong"})
        send(method="notifications/roots/list_changed", params={})
        send(method="notifications/progress", params={"progressToken":"right","progress":1})
        send(method="notifications/message", params={"level":"info","data":"test"})
        send(id=i, result={})
    elif m == "rootsProbe":
        send(id="roots", method="roots/list")
        roots = json.loads(sys.stdin.readline())
        send(id=i, result=roots.get("result", roots.get("error")))
    elif m == "tools/list":
        send(id=i, result={"tools": [], "cursorSeen": p.get("cursor")})
    elif m == "invalidate":
        send(method="notifications/tools/list_changed")
        send(id=i, result={})
    elif m == "tools/call":
        count += 1
        send(id=i, result={"count":count})
    elif i is not None:
        send(id=i, result={})
'''


def rpc(method, msg_id=None, params=None):
    msg = {"jsonrpc": "2.0", "method": method}
    if msg_id is not None:
        msg["id"] = msg_id
    if params is not None:
        msg["params"] = params
    return msg


class Sessions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.script = self.base / "fixture.py"
        self.script.write_text(CHILD, encoding="utf-8")
        self.log = self.base / "frames.log"
        self.state = self.home / "state" / "demo.state.json"
        self.cfg = self.base / "config.json"

    def start(self, *, mode="jsonl", timeout: float = 5, **cfg):
        self.cfg.write_text(json.dumps({"servers": {"demo": {
            "command": PY, "args": ["-I", "-B", str(self.script), str(self.log)], **cfg,
        }}}), encoding="utf-8")
        self.proc = spawn_proxy("demo", self.cfg, self.home, request_timeout=timeout)
        self.addCleanup(self.stop)
        self.mode = mode
        self.received = queue.Queue()
        threading.Thread(target=self.read, daemon=True).start()

    def stop(self):
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=12)
        finally:
            close_proc(self.proc)

    def read(self):
        assert self.proc.stdout is not None
        try:
            while True:
                msg, mode = read_framed_message(cast(BinaryIO, self.proc.stdout))
                self.received.put((msg, mode))
                if msg is None:
                    return
        except (OSError, ValueError) as exc:
            self.received.put((exc, None))

    def send(self, *messages):
        assert self.proc.stdin is not None
        self.proc.stdin.write(b"".join(encode_message(msg, self.mode) for msg in messages))
        self.proc.stdin.flush()

    def receive(self):
        msg, mode = self.received.get(timeout=8)
        self.assertIsInstance(msg, dict)
        self.assertEqual(mode, self.mode)
        return msg

    def call(self, method, msg_id, params=None):
        self.send(rpc(method, msg_id, params))
        msg = self.receive()
        self.assertEqual(msg.get("id"), msg_id)
        return msg

    def frames(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_out_of_order_ids_refresh_barrier_and_cancellation_over_lsp(self):
        self.start(mode="lsp")
        self.send(rpc("slow", 1), rpc("fast", "1"))
        first, second = self.receive(), self.receive()
        self.assertEqual((first["id"], second["id"]), ("1", 1))
        self.assertEqual(first["result"], {"fast": True})
        self.send(rpc("slow", 2), rpc("ping", 3), rpc("tools/list", 4, {"_refresh": True}),
                  rpc("notifications/cancelled", params={"requestId": 2}))
        rows = {msg["id"]: msg for msg in (self.receive(), self.receive(), self.receive())}
        self.assertEqual(rows[3]["result"], {})
        self.assertEqual(rows[4]["error"]["code"], -32004)
        self.assertEqual(rows[2]["error"]["code"], -32800)
        remapped = next(msg["id"] for msg in reversed(self.frames()) if msg.get("method") == "slow")
        self.assertNotEqual(remapped, 2)

    def test_late_response_does_not_complete_reused_client_id(self):
        self.start(timeout=0.4)
        self.call("ping", 0)
        timed_out = self.call("slow", 1)
        self.assertEqual(timed_out["error"]["code"], -32003)
        self.assertEqual(self.call("fast", 1)["result"], {"fast": True})
        self.assertEqual(self.call("ping", 2)["result"], {})

    def test_parent_exit_fails_each_pending_id_without_waiting_for_stdout_eof(self):
        self.start(timeout=12)
        self.send(rpc("hold", 1), rpc("exit_with_stdout_open", 2))
        replies = {row["id"]: row["error"] for row in (self.receive(), self.receive())}
        self.assertEqual(set(replies), {1, 2})
        self.assertEqual({row["code"] for row in replies.values()}, {-32000})
        self.assertTrue(all("child exited" in row["message"] for row in replies.values()))
        self.assertEqual(self.call("fast", 1)["result"], {"fast": True})

    def test_in_flight_limit_and_duplicate_id_leave_ping_available(self):
        self.start(timeout=15)
        self.send(*(rpc("hold", i) for i in range(MAX_PENDING)))
        self.send(rpc("fast", 0), rpc("fast", MAX_PENDING), rpc("ping", MAX_PENDING + 1))
        self.assertEqual(self.receive()["error"]["code"], -32600)
        self.assertEqual(self.receive()["error"]["code"], -32004)
        self.assertEqual(self.receive()["id"], MAX_PENDING + 1)

    def test_unforwarded_list_change_invalidates_default_cache_not_pagination(self):
        self.start()
        self.assertIsNone(self.call("tools/list", 1)["result"]["cursorSeen"])
        self.assertEqual(self.call("tools/list", 2, {"cursor": "page-2"})["result"]["cursorSeen"], "page-2")
        self.assertIsNone(self.call("tools/list", 3)["result"]["cursorSeen"])
        self.call("invalidate", 4)
        self.call("tools/list", 5)
        self.assertEqual(sum(m.get("method") == "tools/list" for m in self.frames()), 3)

    def test_notifications_allowlist_applies_to_valid_live_progress_only(self):
        self.start(mode="lsp", forward_notifications=["notifications/progress"])
        self.assertIn("result", self.call("initialize", 1))
        self.send(rpc("notifications/initialized"), rpc("emit", 2, {"_meta": {"progressToken": "right"}}))
        self.assertEqual(self.receive(), {"jsonrpc": "2.0", "method": "notifications/progress",
                                         "params": {"progressToken": "right", "progress": 1}})
        self.assertEqual(self.receive()["id"], 2)
        self.assertEqual(self.call("ping", 3)["result"], {})
        self.assertEqual(sum(msg.get("method") == "notifications/initialized" for msg in self.frames()), 1)

    def test_reconnect_restores_explicit_context_not_prior_tools(self):
        self.start(stateful=True, soft_idle_seconds=0.35, replay_context=True,
                   forward_notifications=["notifications/message"])
        decl = {"roots": [{"uri": "file:///example", "name": "example"}], "logLevel": "warning"}
        init = self.call("initialize", 1, {"protocolVersion": "2024-11-05", "_standbyReplay": decl,
                                          "capabilities": {"sampling": {}}, "custom": "not replayable"})
        self.assertIn("result", init)
        self.send(rpc("notifications/initialized"))
        self.assertEqual(self.call("tools/call", 2)["result"], {"count": 1})
        wait_for_state(self.state, lambda row: row.get("status") == "sleeping", timeout=10)
        self.send(rpc("rootsProbe", 3))
        wake_notice = self.receive()
        self.assertEqual(wake_notice.get("method"), "notifications/message")
        self.assertEqual(wake_notice["params"]["data"], "configured")
        roots_reply = self.receive()
        self.assertEqual(roots_reply["id"], 3)
        self.assertEqual(roots_reply["result"], {"roots": decl["roots"]})
        frames = self.frames()
        self.assertEqual(sum(m.get("method") == "tools/call" for m in frames), 1)
        settings = [m["params"] for m in frames if m.get("method") == "logging/setLevel"]
        self.assertEqual(settings, [{"level": "warning"}, {"level": "warning"}])
        inits = [m["params"] for m in frames if m.get("method") == "initialize"]
        self.assertEqual(len(inits), 2)
        self.assertEqual(inits[0], inits[1])
        self.assertNotIn("custom", inits[1])
        self.assertEqual(inits[1]["capabilities"], {"roots": {"listChanged": False}})
        assert self.proc.stderr is not None
        self.assertIn(b"stateful + ondemand", self.proc.stderr.readline())
        cache = (self.home / "cache" / "demo.json").read_text(encoding="utf-8")
        self.assertNotIn("file:///example", cache)

    def test_nonopted_declaration_is_rejected_before_child_spawn(self):
        self.start()
        self.assertEqual(self.call("initialize", 1, {"_standbyReplay": {"roots": []}})["error"]["code"], -32602)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.call("rootsProbe", 2)["result"]["code"], -32601)

    def test_active_subscription_defers_soft_idle_but_not_hard_idle(self):
        self.start(soft_idle_seconds=0.2, hard_idle_seconds=1.25, keep_warm=True)
        self.assertIn("result", self.call("resources/subscribe", 1, {"uri": "mem://example"}))
        time.sleep(0.42)
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))["status"], "running")
        stopped = wait_for_state(self.state, lambda row: row.get("status") == "sleeping", timeout=10)
        self.assertEqual(stopped["wake_count"], 1)
        self.assertIn("result", self.call("fast", 2))
        self.assertEqual(sum(m.get("method") == "resources/subscribe" for m in self.frames()), 1)

    def test_close_subscription_releases_soft_idle_exemption(self):
        self.start(soft_idle_seconds=0.2, keep_warm=True)
        self.call("resources/subscribe", 1, {"uri": "mem://example"})
        self.call("resources/unsubscribe", 2, {"uri": "mem://example"})
        wait_for_state(self.state, lambda row: row.get("status") == "sleeping", timeout=10)

    def test_config_and_replay_validation(self):
        for cfg in ({"default_idle_seconds": 20, "servers": {"demo": {"command": PY, "hard_idle_seconds": 10}}},
                    {"servers": {"demo": {"command": PY, "forward_notifications": ["roots/list"]}}},
                    {"servers": {"demo": {"command": PY, "keep_warm": 1}}}):
            self.cfg.write_text(json.dumps(cfg), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(self.cfg)
        for decl in ({"commands": []}, {"roots": [{"uri": "https://example.test"}]},
                     {"roots": [{"uri": "file://host/remote"}]},
                     {"roots": [{"uri": "file:///%2fhost/remote"}]}, {"logLevel": "verbose"}):
            with self.assertRaises(ValueError):
                ReplayContext.parse(decl)

    def test_explicit_tool_trigger_is_generation_scoped_and_hard_bounded(self):
        policy = IdlePolicy.from_config({"idle_exempt_tools": ["open"], "hard_idle_seconds": 60}, 1)
        state = WarmState()
        state.observe(policy, "tools/call", {"name": "open"}, {"isError": True})
        self.assertTrue(policy.should_reap(2, state.warm))
        state.observe(policy, "tools/call", {"name": "open"}, {})
        self.assertFalse(policy.should_reap(2, state.warm))
        self.assertTrue(policy.should_reap(60, state.warm))
        self.assertTrue(policy.should_reap(2, WarmState().warm))

    def test_bad_frames_are_rejected_before_routing(self):
        for data in (b'{"x":NaN}\n', b'{"x":1e999}\n', b'{"x":1}', b' ' * (MAX_FRAME_BYTES + 2),
                     b'Content-Length: 2\r\ncontent-length: 2\r\n\r\n{}',
                     b'Content-Length: +2\r\n\r\n{}', b'X: ' + b'x' * 9000 + b'\n\n',
                     b'Content-Length: 4\r\n\r\n{}', b'{"x":"\xff"}\n'):
            with self.subTest(prefix=data[:32]), self.assertRaises((ValueError, TypeError)):
                read_framed_message(io.BytesIO(data))


if __name__ == "__main__":
    unittest.main()
