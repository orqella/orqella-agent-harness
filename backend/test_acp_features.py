"""In-process ACP v1 fixtures. Never resolve or start an agent executable."""
import os
import queue
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from acp import AcpConnection, AcpError, AcpProtocolError
from acp_features import validate_form_response
from sessions import SessionManager


SCHEMA = {
    "type": "object",
    "properties": {
        "strategy": {"type": "string", "oneOf": [{"const": "safe", "title": "Safe"}]},
        "count": {"type": "integer", "minimum": 1, "maximum": 4},
        "tests": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": ["unit", "ui"]}},
        "notify": {"type": "boolean"},
    },
    "required": ["strategy", "count"],
}


def update(conn, sid, kind, **data):
    conn._dispatch({"method": "session/update", "params": {
        "sessionId": sid, "update": {"sessionUpdate": kind, **data},
    }})


class AcpFeaturesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.manager = SessionManager(os.path.join(self.root, "data"), {"allow_adapter_install": False})
        self.addCleanup(self.manager.close)
        self.manager.host_home_dir = self.root
        self.manager.set_registry({
            "revision": self.manager.registry_revision,
            "version": 1, "default": "a",
            "harnesses": [{"id": name, "label": name, "kind": "acp", "command": "unused",
                           "delegate_fs": name != "off", "delegate_terminal": name != "off"}
                          for name in ("a", "b", "off")],
        })

    def connect(self, harness, sid="same"):
        conn = AcpConnection(self.manager.entry(harness), self.manager)
        self.manager.connections[harness] = conn
        cwd = os.path.join(self.root, harness)
        os.makedirs(cwd, exist_ok=True)
        row = self.manager._new_row(harness, sid, cwd, "Root")
        conn.sessions[sid] = {"cwd": cwd, "roots": [cwd]}
        return conn, row

    def test_colliding_ids_stale_callbacks_and_early_updates(self):
        a, first = self.connect("a")
        b, second = self.connect("b")
        self.assertIsNone(self.manager.find_by_harness_session("same"))
        self.assertIs(second, self.manager.find_by_harness_session("same", "b"))
        update(b, "same", "session_info_update", title="B only")
        self.assertEqual(first["title"], "Root")
        self.assertEqual(second["title"], "B only")
        self.manager.connections["b"] = AcpConnection(b.entry, self.manager)
        update(b, "same", "session_info_update", title="stale")
        self.manager.detached("same", "stale", connection=b)
        self.assertEqual((second["title"], second["status"]), ("B only", "idle"))
        with self.assertRaises(AcpError):
            b.handle_request("fs/write_text_file", {"sessionId": "same", "path": second["cwd"] + "/x", "content": "x"})

        def new(*args, **kwargs):
            update(a, "new", "subagent_update", sessionId="child", title="Worker")
            update(a, "child", "agent_message_chunk", content={"type": "text", "text": "early"})
            return {"sessionId": "new"}

        a.request = new
        a.new_session(first["cwd"])
        update(a, "new", "available_commands_update", availableCommands=[{"name": "ready"}])
        row = self.manager._new_row("a", "new", first["cwd"], "Fresh")
        a.bind_session("new")
        self.assertEqual(self.manager.events[row["id"]][1]["child_title"], "Worker")
        self.assertEqual(row["commands"][0]["name"], "ready")

    def test_one_initializer_per_harness_no_global_wait(self):
        blocked, release, other = threading.Event(), threading.Event(), threading.Event()
        starts, results = [], []

        def initialize(conn):
            starts.append(conn.entry["id"])
            if conn.entry["id"] == "a":
                blocked.set()
                release.wait(3)
            else:
                other.set()

        with patch.object(AcpConnection, "initialize", initialize), patch.object(AcpConnection, "alive", return_value=True):
            threads = [threading.Thread(target=lambda name=name: results.append(self.manager.connection(name)))
                       for name in ("a", "a", "b")]
            threads[0].start()
            self.assertTrue(blocked.wait(1))
            threads[1].start()
            threads[2].start()
            try:
                self.assertTrue(other.wait(1))
            finally:
                release.set()
                for thread in threads:
                    thread.join(2)
        self.assertEqual(starts, ["a", "b"])
        self.assertEqual(results.count(self.manager.connections["a"]), 2)

    def test_only_negotiated_roots_survive_reload_and_early_request(self):
        conn, row = self.connect("a")
        extra = os.path.join(self.root, "extra")
        os.mkdir(extra)
        conn.request = Mock(return_value={"sessionId": "first"})
        conn.new_session(row["cwd"], [extra])
        self.assertNotIn("additionalDirectories", conn.request.call_args.args[1])
        self.assertNotIn(extra, conn.roots("first"))
        conn.bind_session("first")
        conn.capabilities = {"sessionCapabilities": {"additionalDirectories": {}}}
        conn.request.return_value = {"sessionId": "second"}
        conn.new_session(row["cwd"], [extra])
        replies = queue.Queue()
        conn._write = replies.put
        update(conn, "second", "subagent_update", sessionId="child")
        conn._dispatch({"id": 22, "method": "fs/write_text_file", "params": {
            "sessionId": "child", "path": os.path.join(extra, "test"), "content": "ok",
        }})
        self.manager._new_row("a", "second", row["cwd"], "Second")
        conn.bind_session("second")
        self.assertEqual(replies.get(timeout=3)["result"], {})
        conn.load_session("second", row["cwd"])
        self.assertEqual(conn.request.call_args.args[1]["additionalDirectories"], [extra])
        self.assertEqual(conn.roots("child"), [])

    def test_capabilities_version_and_negotiated_steering(self):
        conn, _ = self.connect("off")
        conn.start = Mock()
        conn.request = Mock(return_value={"protocolVersion": 1, "_meta": {"steering": {"supported": False}}})
        conn.initialize()
        caps = conn.request.call_args.args[1]["clientCapabilities"]
        self.assertEqual(caps["elicitation"], {"form": {}})
        self.assertEqual(caps["subagents"], {})
        self.assertEqual(caps["plan"], {})
        self.assertEqual(caps["session"]["notices"], {})
        self.assertEqual(caps["session"]["compaction"], {})
        self.assertNotIn("fs", caps)
        self.assertNotIn("terminal", caps)
        with self.assertRaises(AcpError):
            conn.steer("same", [])
        conn.request.return_value = {"protocolVersion": 1, "_meta": {"steering": {"supported": True}}}
        conn.initialize()
        conn.request.return_value = {"outcome": "injected"}
        blocks = [{"type": "text", "text": "adjust"}]
        conn.steer("same", blocks)
        method, params = conn.request.call_args.args
        self.assertEqual((method, params["prompt"]), ("_session/steering", blocks))
        self.assertEqual(params["_meta"]["steering"]["idleBehavior"], "promptRequired")
        conn.request.return_value = {"outcome": "promptRequired"}
        with self.assertRaises(AcpError):
            conn.steer("same", blocks)
        conn.request.return_value = {"protocolVersion": 2}
        with self.assertRaises(AcpProtocolError):
            conn.initialize()

    def test_scoped_delegation_and_terminal_ownership(self):
        a, first = self.connect("a")
        b, second = self.connect("b")
        off, disabled = self.connect("off")
        for conn, path in ((b, first["cwd"]), (off, disabled["cwd"])):
            with self.assertRaises(AcpError):
                conn.handle_request("fs/write_text_file", {"sessionId": "same", "path": path + "/test", "content": "x"})
        with self.assertRaises(AcpError):
            off.handle_request("terminal/create", {"sessionId": "same", "command": "unused"})
        with self.assertRaises(AcpError):
            a.handle_request("fs/read_text_file", {"path": first["cwd"] + "/test"})
        with self.assertRaises(AcpError):
            self.manager.write_text(first["cwd"] + "/test", "ambiguous")
        child_dir = os.path.join(first["cwd"], "child")
        os.mkdir(child_dir)
        os.symlink(second["cwd"], os.path.join(child_dir, "escape"))
        update(a, "same", "subagent_update", sessionId="sub", cwd=child_dir)
        update(a, "sub", "subagent_update", sessionId="nested")
        target = {"sessionId": "nested", "path": child_dir + "/test"}
        a.handle_request("fs/write_text_file", {**target, "content": "one\ntwo\nthree"})
        text = a.handle_request("fs/read_text_file", {**target, "line": 2, "limit": 1})
        self.assertEqual(text["content"], "two\n")
        for path in (child_dir + "/escape/test", first["cwd"] + "/outside"):
            with self.assertRaises(AcpError):
                a.handle_request("fs/write_text_file", {**target, "path": path, "content": "x"})
        term = a.handle_request("terminal/create", {
            "sessionId": "nested", "command": sys.executable,
            "args": ["-c", "import os; print(os.getcwd(), os.getenv('ORQELLA_PRIVATE'))"],
            "env": [{"name": "ORQELLA_PRIVATE", "value": "no"}],
        })
        for conn, sid in ((b, "same"), (a, "same"), (a, "sub")):
            with self.assertRaises(AcpError):
                conn.handle_request("terminal/output", {**term, "sessionId": sid})
        self.manager.close_terminals("same", b)
        term["sessionId"] = "nested"
        a.handle_request("terminal/wait_for_exit", term)
        self.assertEqual(a.handle_request("terminal/output", term)["output"].strip(), child_dir + " None")
        a.handle_request("terminal/release", term)
        self.assertNotIn(term["terminalId"], self.manager.terminals)
        update(a, "same", "subagent_update", sessionId="sub", cwd=second["cwd"])
        self.assertFalse(a.roots("nested"))
        update(a, "same", "subagent_update", sessionId="sub", cwd=None)
        self.assertEqual(a.roots("nested"), [first["cwd"]])

    def test_child_replay_and_sparse_patches(self):
        conn, row = self.connect("a")
        def replay(*args, **kwargs):
            update(conn, "same", "subagent_update", sessionId="sub", capabilities={"cancel": {}},
                   title="Research", state={"state": "running"})
            update(conn, "sub", "session_info_update", title="Private")
            update(conn, "sub", "usage_update", used=1, size=100)
            update(conn, "sub", "available_commands_update", availableCommands=[{"name": "private"}])
            return {}
        with patch.object(conn, "request", replay):
            conn.load_session("same", row["cwd"])
        self.assertEqual(row["title"], "Root")
        self.assertNotIn("usage", row)
        self.assertFalse(row.get("commands"))
        events = self.manager.events[row["id"]]
        self.assertEqual(events[0]["status"], "unknown")
        with self.assertRaises(AcpError):
            conn.cancel("sub")
        conn.notify = Mock()
        update(conn, "same", "subagent_update", sessionId="sub", capabilities={"cancel": {}})
        conn.cancel("sub")
        conn.notify.assert_called_once_with("session/cancel", {"sessionId": "sub"})
        update(conn, "sub", "tool_call", toolCallId="t", title="Lookup", content=[{"type": "session", "sessionId": "same"}])
        update(conn, "sub", "tool_call_update", toolCallId="t", status="completed")
        update(conn, "sub", "tool_call_update", toolCallId="t", content=[], locations=[])
        self.assertEqual(events[-3]["content"][0]["sessionId"], "same")
        self.assertNotIn("content", events[-2])
        self.assertNotIn("title", events[-2])
        self.assertEqual(events[-1]["content"], [])
        self.assertTrue(all(e["child_title"] == "Research" for e in events))

    def test_plans_compaction_and_live_notices(self):
        conn, row = self.connect("a")
        update(conn, "same", "plan_update", plan={"planId": "p", "type": "markdown", "content": "# Plan"})
        events = self.manager.events[row["id"]]
        self.assertEqual(events[-1]["markdown"], "# Plan")
        update(conn, "same", "plan_removed", planId="other")
        self.assertFalse(events[-1]["removed"])
        update(conn, "same", "plan_removed", planId="p")
        self.assertTrue(events[-1]["removed"])
        update(conn, "same", "compaction_summary_chunk", compactionId="c", content={"type": "text", "text": "kept"})
        update(conn, "same", "compaction_update", compactionId="c", status="completed")
        self.assertEqual(events[-1]["update"]["message"], "kept")
        update(conn, "same", "compaction_update", compactionId="c", status="completed", summary=None)
        self.assertEqual(events[-1]["update"]["message"], "")
        subscription = self.manager.subscribe(row["id"])
        update(conn, "same", "notice", title="Warning", description="live only", severity="warning")
        self.assertEqual(subscription.get(timeout=1)["update"]["message"], "live only")
        self.assertNotIn("live only", str(self.manager.transcript(row["id"])))

    def test_child_form_permission_and_wire_cancellation(self):
        conn, row = self.connect("a")
        update(conn, "same", "subagent_update", sessionId="sub", title="Tester")
        replies = queue.Queue()
        conn._write = replies.put
        subscription = self.manager.subscribe(row["id"])
        def request(wire_id, method, **params):
            conn._dispatch({"id": wire_id, "method": method, "params": {"sessionId": "sub", **params}})
            while True:
                event = subscription.get(timeout=2)
                if event["type"].endswith("_request"):
                    self.assertEqual(event["child_title"], "Tester")
                    return event["request_id"]

        form = {"mode": "form", "message": "Choose", "requestedSchema": SCHEMA}
        request_id = request(1, "elicitation/create", **form)
        with self.assertRaises(ValueError):
            self.manager.resolve_permission(request_id, {"action": "accept", "content": {}})
        self.assertIn(request_id, self.manager.pending_permissions)
        request(2, "session/request_permission", toolCall={"toolCallId": "t"},
                options=[{"optionId": "no", "name": "Skip it", "kind": "reject_once"}])
        accept = {"action": "accept", "content": {"strategy": "safe", "count": 3, "tests": ["ui"], "notify": False}}
        self.manager.resolve_permission(request_id, accept)
        self.assertEqual(replies.get(timeout=2)["result"], accept)
        self.assertEqual(row["status"], "waiting")
        conn._dispatch({"method": "$/cancel_request", "params": {"requestId": 2}})
        self.assertEqual(replies.get(timeout=2)["result"], {"outcome": {"outcome": "cancelled"}})
        self.assertFalse(self.manager.pending_permissions)
        request(3, "elicitation/create", **form)
        update(conn, "same", "subagent_update", sessionId="sub", state={"state": "idle", "stopReason": "cancelled"})
        self.assertEqual(replies.get(timeout=2)["result"], {"action": "cancel"})
        request(4, "elicitation/create", **form)
        conn.close()
        self.assertEqual(replies.get(timeout=2)["result"], {"action": "cancel"})
        resolved = [e for e in self.manager.events[row["id"]] if e["type"] == "permission_resolved"]
        self.assertEqual([e["label"] for e in resolved], ["Answered", "Cancelled", "Cancelled", "Cancelled"])
        self.assertTrue(all("content" not in event for event in resolved))

    def test_overlapping_permission_ids_are_cancelled_per_connection(self):
        connections = [self.connect(name) for name in ("a", "b")]
        replies = []
        pending = []
        for conn, row in connections:
            replies.append(queue.Queue())
            conn._write = replies[-1].put
            peer = self.manager.subscribe(row["id"])
            conn._dispatch({"id": 1, "method": "session/request_permission", "params": {
                "sessionId": "same", "toolCall": {"toolCallId": "call"},
                "options": [{"optionId": "deny", "name": "Not this time", "kind": "reject_once"}],
            }})
            pending.append(peer.get(timeout=2)["request_id"])
        connections[0][0]._dispatch({"method": "$/cancel_request", "params": {"requestId": 1}})
        self.assertEqual(replies[0].get(timeout=2)["result"]["outcome"]["outcome"], "cancelled")
        self.manager.resolve_permission(pending[1], "deny")
        self.assertEqual(replies[1].get(timeout=2)["result"]["outcome"]["optionId"], "deny")
        events = self.manager.events[connections[1][1]["id"]]
        self.assertEqual(next(e["label"] for e in events if e["type"] == "permission_resolved"), "Not this time")

    def test_reject_unsupported_or_invalid_form_values(self):
        conn, _ = self.connect("a")
        with self.assertRaises(AcpError) as error:
            conn.handle_request("elicitation/create", {"mode": "url", "sessionId": "same"})
        self.assertEqual(error.exception.code, -32602)
        for values in ({}, {"count": 2, "strategy": "wrong"}, {"strategy": "safe", "count": True},
                       {"strategy": "safe", "count": 2, "tests": ["other"]}, {"strategy": "safe", "count": 5}):
            with self.assertRaises(ValueError):
                validate_form_response(SCHEMA, {"action": "accept", "content": values})
        self.assertEqual(validate_form_response(SCHEMA, {"action": "decline", "content": {"ignored": True}}),
                         {"action": "decline"})
