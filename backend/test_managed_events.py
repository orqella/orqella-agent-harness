"""Synthetic OpenCode V2 events. No service discovery, startup, or model calls."""
import json
import tempfile
import threading
import unittest
from unittest import mock

import opencode_service as service
from sessions import SessionManager


class ManagedEventsTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.request = self.enterContext(mock.patch.object(service, "request", return_value={"data": []}))
        self.enterContext(mock.patch.object(SessionManager, "_ensure_running_service_mcp"))
        self.enterContext(mock.patch.object(SessionManager, "_ensure_service_watch"))
        self.enterContext(mock.patch.object(SessionManager, "_schedule_service_refresh"))
        self.manager = SessionManager(root.name)
        self.addCleanup(self.manager.close)
        self.manager.host_home_dir = root.name
        self.entry = {"id": "test", "kind": "acp", "transport": "opencode"}
        self.manager.registry = {"harnesses": [self.entry]}
        self.row = self.manager._new_row("test", "ses_1", root.name, "Synthetic")
        self.sid = self.row["id"]
        self.permission = {
            "sessionID": "ses_1", "id": "per_1", "action": "bash", "resources": ["pwd"],
            "metadata": {"command": "pwd", "token": "private"}, "source": {"id": "call_1"},
        }
        self.form = {
            "sessionID": "ses_1", "id": "frm_1", "title": "Pick settings",
            "metadata": {"private": True}, "fields": [
                {"key": "enable", "type": "boolean", "required": True, "default": False},
                {"key": "count", "type": "integer", "minimum": 0},
                {"key": "names", "type": "multiselect", "options": [{"value": "a", "label": "A"}]},
                {"key": "hidden", "type": "string", "default": "private", "hidden": True},
                {"key": "link", "type": "external", "url": "https://private"},
            ],
        }

    def send(self, kind, *, created=None, **data):
        if kind != "form.created":
            data.setdefault("sessionID", "ses_1")
        self.manager.handle_service_event("test", {"type": kind, "data": data, "created": created})

    def events(self, kind):
        return [e for e in self.manager.events.get(self.sid, []) if e["type"] == kind]

    def test_permission_and_form_replies_are_scoped_and_private(self):
        other = self.manager._new_row("other", "ses_1", self.row["cwd"], "Other harness")
        self.manager._new_row("test", "ses_2", self.row["cwd"], "Other session")
        self.send("session.execution.started")
        self.send("permission.asked", **self.permission)
        self.send("form.created", form=self.form)
        self.send("permission.asked", **self.permission)
        self.send("permission.replied", sessionID="ses_2", requestID="per_1", reply="reject")
        self.assertFalse(self.manager.events.get(other["id"]))
        self.assertEqual(len(self.events("permission_request")), 1)
        self.assertEqual(self.row["status"], "waiting")
        permission, form = self.manager.public_session(self.row)["pending"]
        self.assertEqual(permission["tool_call"]["call_id"], "call_1")
        self.assertEqual(permission["tool_call"]["raw_input"]["command"], "pwd")
        self.assertEqual(form["schema"]["required"], ["enable"])
        self.assertEqual(form["schema"]["properties"]["names"]["items"]["enum"], ["a"])
        self.assertFalse(form["schema"]["properties"]["enable"]["default"])
        self.assertNotIn("private", json.dumps([permission, form]))
        self.manager.resolve_permission("per_1", "reject_once", self.sid)
        self.assertEqual(self.request.call_args.args[2:], (
            "POST", "/api/session/ses_1/permission/per_1/reply", {"decision": "reject"},
        ))
        self.assertEqual(self.row["status"], "waiting")
        answer = {"enable": False, "count": 0, "names": ["a"]}
        self.manager.resolve_permission("frm_1", {"action": "accept", "content": answer}, self.sid)
        self.assertEqual(self.request.call_args.args[2:], (
            "POST", "/api/session/ses_1/form/frm_1/reply", {"answer": answer},
        ))
        self.send("form.replied", id="frm_1", answer={"hidden": "private"})
        self.assertEqual(self.row["status"], "working")
        self.assertEqual([e["option_id"] for e in self.events("permission_resolved")], ["reject_once", "accept"])
        self.assertNotIn("private", json.dumps(self.manager.events[self.sid]))

    def test_invalid_and_declined_forms(self):
        self.send("form.created", form=self.form)
        for content in ({}, {"enable": "false"}, {"enable": True, "names": ["invalid"]},
                        {"enable": False, "count": -1}, {"enable": True, "hidden": "injected"}):
            with self.assertRaises(ValueError):
                self.manager.resolve_permission("frm_1", {"action": "accept", "content": content}, self.sid)
        self.request.assert_not_called()
        self.manager.resolve_permission("frm_1", {"action": "decline"}, self.sid)
        self.assertEqual(self.request.call_args.args[2:], ("DELETE", "/api/session/ses_1/form/frm_1"))
        self.assertFalse(self.manager.pending_permissions)

    def test_reconnect_only_restores_outstanding_and_handles_live_answers(self):
        self.send("permission.asked", **self.permission)
        self.manager._service_ready.add("test")
        self.manager._service_disconnected("test")
        self.assertNotIn("test", self.manager._service_ready)
        self.assertEqual(self.row["phase"], "reconnecting")
        sessions = {"data": [{"id": "ses_1", "time": {"busy": 1}}]}
        self.request.side_effect = [
            sessions, {"data": []}, {"data": [self.form]},
            sessions, {"data": [self.permission]}, {"data": []},
        ]
        self.manager._service_resync("test")
        self.assertEqual(list(self.manager.pending_permissions), ["frm_1"])
        self.assertEqual(self.row["status"], "waiting")
        self.assertNotIn("phase", self.row)
        self.manager._service_resync("test")
        self.assertEqual(list(self.manager.pending_permissions), ["per_1"])

        def racing_get(entry, home, method, path, **kwargs):
            if path.endswith("/permission"):
                self.send("permission.replied", requestID="per_1", reply="reject")
                return {"data": [self.permission]}  # stale response
            if path.endswith("/form"):
                self.send("form.created", form=self.form)
                return {"data": []}
            return sessions

        self.request.side_effect = racing_get
        self.manager._service_resync("test")
        self.assertEqual(list(self.manager.pending_permissions), ["frm_1"])
        self.assertEqual(self.events("permission_resolved")[-1]["label"], "Rejected")
        self.send("form.cancelled", id="frm_1")
        self.assertEqual(self.row["status"], "working")

    def test_failed_pending_snapshot_is_not_an_answer(self):
        self.send("permission.asked", **self.permission)
        self.request.side_effect = [
            {"data": [{"id": "ses_1", "time": {"busy": 1}}]}, service.ServiceError(), {"data": [self.form]},
        ]
        self.manager._service_resync("test")
        self.assertEqual(set(self.manager.pending_permissions), {"frm_1", "per_1"})
        self.assertFalse(self.events("permission_resolved"))

    def test_slow_reconnect_does_not_block_reader_or_commit_after_eof(self):
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        resync = self.manager._service_resync

        def synchronize(*args):
            try:
                resync(*args)
            finally:
                done.set()

        def delayed(*args, **kwargs):
            started.set()
            release.wait(2)
            return [{"id": "ses_1", "time": {"idle": 2}, "model": {"id": "stale"}}]

        def frames(*args):
            yield {"type": "server.connected", "data": {}}
            started.wait(1)
            yield {"type": "permission.asked", "data": self.permission}

        with mock.patch.object(service, "events", side_effect=frames), \
             mock.patch.object(service, "list_sessions", side_effect=delayed), \
             mock.patch.object(self.manager, "_service_resync", side_effect=synchronize), \
             mock.patch("sessions.time.sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                self.manager._service_event_loop("test")
            release.set()
            self.assertTrue(done.wait(1))
        self.assertEqual(self.row["status"], "waiting")
        self.assertIn("per_1", self.manager.pending_permissions)
        self.assertNotIn("test", self.manager._service_ready)
        self.assertFalse(self.events("model"))

    def test_live_and_replayed_tool_states_match_and_are_bounded(self):
        tool = {"assistantMessageID": "msg_1", "id": "tool"}
        self.send("session.tool.input.started", **tool, name="bash", created=100)
        self.send("session.tool.called", **tool, input={"command": "pwd", "env": {"secret": "private"}}, created=110)
        self.send("session.tool.progress", **tool, metadata={"token": "private"})
        error = {"message": "not found", "response": {"body": "private"}}
        metadata = {"exit": 127, "status": "completed", "token": "private"}
        self.send("session.tool.failed", **tool, error=error, metadata=metadata, created=130)
        live = self.events("tool_call")
        self.assertEqual([e["status"] for e in live], ["streaming", "in_progress", "in_progress", "failed"])
        self.assertEqual(live[-1]["title"], "pwd")
        self.assertEqual(live[-1]["duration_ms"], 20)
        self.assertEqual(live[-1]["exit_code"], 127)
        self.assertIn("not found", live[-1]["raw_output"])
        parts = [
            {"type": "tool", "name": "bash", "id": "tool", "time": {"ran": 110, "completed": 130},
             "state": {"status": "error", "input": {"command": "pwd"}, "metadata": metadata, "error": error}},
            {"type": "tool", "state": {"status": "streaming", "input": "private"}},
            {"type": "tool", "state": {"status": "running"}},
            {"type": "tool", "state": {"status": "new-state"}},
        ]
        events = self.manager._service_events(self.sid, [{"id": "msg_1", "type": "assistant", "content": parts}])
        self.assertEqual([e["status"] for e in events], ["failed", "streaming", "in_progress", "unknown"])
        for k, v in events[0].items():
            self.assertEqual(live[-1][k], v, k)
        self.assertNotIn("private", json.dumps(live + events))

    def test_changes_shell_and_child_details(self):
        self.send("session.tool.called", id="c", name="edit", input={"filePath": "a", "newString": "new"})
        self.send("session.tool.success", id="c", metadata={
            "filediff": {"file": "a", "before": "old", "after": "new", "additions": 1, "deletions": 1}})
        proposal, result = self.events("tool_call")
        self.assertTrue(proposal["content"][0]["proposed"])
        self.assertFalse(result["content"][0]["proposed"])
        self.assertEqual(result["content"][0]["oldText"], "old")
        self.assertEqual(result["additions"], 1)
        self.send("session.shell.ended", shell={"id": "sh", "file": "private", "command": "pwd",
                  "status": "exited", "exit": 0}, output={"output": "/work"})
        shell = self.events("tool_call")[-1]
        self.assertEqual((shell["title"], shell["exit_code"], shell["raw_output"]), ("pwd", 0, "/work"))
        self.send("session.created", sessionID="ses_child", parentID="ses_1", title="Research")
        self.send("session.execution.started", sessionID="ses_child")
        self.send("session.text.delta", sessionID="ses_child", delta="private")
        self.send("session.execution.succeeded", sessionID="ses_child")
        self.assertEqual(self.events("subagent")[-1]["update"], {"title": "Research", "status": "completed"})
        self.assertNotIn("private", json.dumps(self.manager.events[self.sid]))

    def test_replay_outcomes_thought_timing_files_and_shell(self):
        rows = [
            {"type": "compaction", "reason": "auto", "status": "completed", "summary": "private"},
            {"type": "shell", "shellID": "sh", "command": "test", "status": "exited", "exit": 1,
             "output": {"output": "failure", "truncated": True}},
            {"type": "assistant", "id": "msg", "native": {"value": "private"},
             "content": [{"type": "reasoning", "text": "checking", "time": {"created": 10, "completed": 42}}],
             "snapshot": {"start": "private", "files": ["a.py"]},
             "retry": {"at": 100, "attempt": 1, "error": {"message": "retry", "response": {"body": "private"}}}},
            {"type": "idle", "outcome": "failed", "error": {"message": "no luck"}},
        ]
        events = self.manager._service_events(self.sid, rows)
        self.assertEqual([e["type"] for e in events], [
            "notice", "tool_call", "message", "notice", "notice", "error", "turn_end",
        ])
        self.assertEqual(events[1]["status"], "failed")
        self.assertTrue(events[1]["truncated"])
        self.assertEqual(events[2]["duration_ms"], 32)
        self.assertEqual(events[3]["update"]["files"], ["a.py"])
        self.assertEqual(events[4]["update"]["retry_at"], 100)
        self.assertEqual(events[5]["error"], "no luck")
        self.assertNotIn("private", json.dumps(events))

    def test_retry_outcome_and_queued_turn_signal(self):
        error = {"message": "busy", "response": {"body": "private"}}
        self.send("session.retry.scheduled", error=error, attempt=2, at=1000)
        self.assertEqual(self.row["phase"], "retrying")
        self.assertEqual(self.events("notice")[-1]["update"]["retry_at"], 1000)
        self.send("session.step.started")
        self.assertNotIn("phase", self.row)
        with mock.patch.object(self.manager, "_complete_turn") as complete:
            for outcome in ("failed", "interrupted", "succeeded"):
                self.send("session.execution.started")
                self.send(f"session.execution.{outcome}", error=error)
            self.assertEqual(complete.call_args_list, [mock.call(self.sid, ok) for ok in (False, False, True)])
        self.assertEqual(self.events("error")[-1]["error"], "busy")
        self.assertEqual([e["stop_reason"] for e in self.events("turn_end")], ["failed", "interrupted", "end_turn"])
        self.assertNotIn("private", json.dumps(self.manager.events[self.sid]))

    def test_slow_usage_does_not_delay_approval_or_override_later_step(self):
        entered, release, published = threading.Event(), threading.Event(), threading.Event()
        emit = self.manager._emit

        def lookup(*args):
            entered.set()
            release.wait(2)
            return 1000

        def observe(sid, event):
            emit(sid, event)
            if event["type"] == "usage":
                published.set()

        with mock.patch.object(service, "model_context", side_effect=lookup), \
             mock.patch.object(self.manager, "_emit", side_effect=observe):
            self.send("session.step.started", model={"providerID": "p", "id": "m"})
            self.send("session.step.ended", tokens={"input": 11})
            self.assertTrue(entered.wait(1))
            self.send("session.step.ended", tokens={"input": 19, "cache": {"read": 1}})
            self.send("permission.asked", **self.permission)
            self.assertEqual(self.row["status"], "waiting")
            self.assertFalse(published.is_set())
            release.set()
            self.assertTrue(published.wait(1))
        self.assertEqual(self.row["usage"]["used"], 20)
        self.assertEqual(len(self.events("usage")), 1)

    def test_prompt_echo_race_explicit_delivery_and_fast_completion(self):
        def ack(entry, home, method, path, body, **kwargs):
            self.assertEqual(body["delivery"], "queue")
            self.send("session.inbox.enqueued", inboxID="msg_1", item={"type": "user", "payload": {"text": "hi"}})
            self.send("session.execution.started")
            self.send("session.execution.succeeded")
            return {"data": {"id": "msg_1", "delivery": "queue"}}

        self.request.side_effect = ack
        self.manager.turns(self.sid).submit({"text": "hi", "client_id": "client_a"})
        self.assertEqual(self.row["status"], "idle")
        self.assertEqual([e["client_id"] for e in self.events("message")], ["client_a"])
        with self.assertRaises(ValueError):
            self.manager._prompt_service(self.row, self.entry, "now", [], steer=True)
        self.send("session.execution.started")
        with self.assertRaises(ValueError):
            self.manager._prompt_service(self.row, self.entry, "later", [])
        self.request.side_effect = None
        self.request.return_value = {"data": {"id": "msg_2", "delivery": "steer"}}
        self.manager._prompt_service(self.row, self.entry, "now", [], steer=True)
        self.assertEqual(self.request.call_args.args[4]["delivery"], "steer")
