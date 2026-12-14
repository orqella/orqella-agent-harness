"""Transcript paging, stream handoff and refresh races without live agents."""
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

import sessions


def message(text, ident="", role="agent"):
    return {"type": "message", "role": role, "message_id": ident,
            "content": {"type": "text", "text": text}}


def texts(events):
    return [event["content"]["text"] for event in events if event["type"] == "message"]


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with mock.patch.object(sessions.SessionManager, "_ensure_running_service_mcp"):
            self.manager = sessions.SessionManager(directory.name)
        self.addCleanup(self.manager.close)
        self.manager.native_activity = lambda: {}
        self.row = self.manager._new_row("opencode", "upstream", directory.name, "test")
        self.sid = self.row["id"]

    def emit(self, event):
        self.manager._emit(self.sid, event)

    def page(self, limit=80, before=""):
        return self.manager.transcript(self.sid, limit=limit, before=before)

    def test_tail_folds_across_blocks_and_keeps_tool_boundaries(self):
        self.emit(message("older", "1"))
        self.emit(message("before"))
        output = "large" * 20000
        self.emit({"type": "tool_call", "call_id": "a", "raw_output": output,
                   "content": [{"type": "content", "content": {"type": "text", "text": output}}]})
        for text in ("after ", "🍂" * 20000, "!"):
            self.emit(message(text))
        self.assertEqual(self.manager._transcript_sequence(self.row["transcript"]), 6)
        with mock.patch.object(self.manager.store, "read_jsonl", side_effect=AssertionError):
            page = self.page(2)
            self.assertEqual(texts(page["events"]), ["after " + "🍂" * 20000 + "!"])
            self.assertEqual(page["events"][0]["content"][0]["content"]["text"], output)
            self.assertFalse(page["events"][0].get("raw_output"))
            self.assertEqual(page["last_seq"], 6)
            self.emit(message("more"))
            prior = self.page(2, page["before"])
            self.assertEqual(texts(prior["events"]), ["older", "before"])
            self.assertEqual(prior["before"], "")
        self.assertEqual(len(self.manager.transcript(self.sid, 1)), 6)
        self.assertEqual(self.manager.transcript(self.sid)[2]["raw_output"], output)

    def test_nested_legacy_history_is_older_than_all_regular_rows(self):
        self.emit(message("5", "5"))
        for batch in (["3", "4"], ["1", "2"]):
            self.manager._emit(self.sid, {"type": "history", "events": [
                message(value, value) for value in batch
            ]}, broadcast=False)
        self.emit(message("6", "6"))
        self.emit({"type": "queue", "queue": {"items": ["draft"]}})
        self.emit({"type": "permission_request", "request_id": "stale"})
        self.emit({"type": "form_request", "request_id": "answered"})
        before = ""
        result = []
        for _ in range(7):
            page = self.page(1, before)
            self.assertEqual(len(page["events"]), 1)
            result[:0] = texts(page["events"])
            before = page["before"]
            if not before:
                break
        self.assertEqual(result, list("123456"))
        self.assertEqual(before, "")

    def test_in_memory_catchup_and_ordered_cutover(self):
        self.emit(message("base"))
        page = self.page()
        self.manager._emit(self.sid, {"type": "history", "events": [message("old")]}, broadcast=False)
        self.emit(message("after"))
        with mock.patch.object(self.manager.store, "read_jsonl", side_effect=AssertionError):
            peer, catchup, _, high = self.manager.subscribe(self.sid, page["last_seq"], page["generation"])
        self.assertEqual(texts(catchup), ["after"])
        self.assertEqual(high, 2)
        writers = [threading.Thread(target=lambda: [self.emit(message("x")) for _ in range(20)])
                   for _ in range(4)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join()
        self.assertEqual([peer.get_nowait()["seq"] for _ in range(80)], list(range(3, 83)))
        self.manager.events[self.sid] = self.manager.events[self.sid][-1:]
        self.assertEqual(self.manager.subscribe(self.sid, 2, page["generation"])[1], [{"type": "resync"}])
        self.assertEqual(self.manager.subscribe(self.sid, 82, "other")[1], [{"type": "resync"}])

    def test_overflow_invalidates_the_stream_including_queue_pushes(self):
        peer = self.manager.subscribe(self.sid)
        peer.maxsize = 1
        self.emit(message("a"))
        peer.put_nowait({"type": "queue"})
        self.emit(message("b"))
        self.assertEqual(peer.get_nowait(), {"type": "resync"})
        self.assertTrue(peer.empty())

    def test_acp_failed_or_empty_load_never_publishes_partial_history(self):
        self.row["harness"] = "claude"
        self.emit(message("old"))
        snapshot = self.page()
        peer = self.manager.subscribe(self.sid)
        connection = mock.Mock(capabilities={"loadSession": True}, agent_info={})
        connection.roots.return_value = []

        def load(*args):
            self.emit(message("partial"))
            self.assertEqual(self.page(), snapshot)
            raise RuntimeError("interrupted")

        with mock.patch.object(self.manager, "connection", return_value=connection), \
                mock.patch.object(self.manager, "entry", return_value={"kind": "acp"}):
            connection.load_session.side_effect = load
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.manager.refresh(self.sid)
            connection.load_session.side_effect = lambda *args: self.emit({"type": "commands"})
            with self.assertRaisesRegex(ValueError, "did not replay"):
                self.manager.refresh(self.sid)
        self.assertEqual(self.page(), snapshot)
        self.assertTrue(peer.empty())

    def service_event(self, kind, **data):
        self.manager.handle_service_event("opencode", {
            "type": "session." + kind, "data": {"sessionID": "upstream", **data},
        })

    def test_refresh_swaps_then_reconciles_overlapping_provider_stream(self):
        self.emit(message("old1", "1"))
        self.emit(message("old2", "2"))
        snapshot = self.page(1)
        peer, *_ = self.manager.subscribe(self.sid, snapshot["last_seq"], snapshot["generation"])

        def fetch(*args, **kwargs):
            self.service_event("inbox.enqueued", inboxID="m", item={"type": "user", "payload": {"text": "ask"}})
            self.service_event("execution.started")
            self.service_event("text.delta", assistantMessageID="a", delta="hel")
            self.service_event("text.delta", assistantMessageID="a", delta="lo!")
            self.service_event("text.ended", assistantMessageID="a", text="hello!")
            self.assertEqual(self.page(1), snapshot)
            return [{"type": "assistant", "id": "a", "content": [{"type": "text", "text": "hello"}]},
                    {"type": "user", "id": "m", "text": "ask"}], "older"

        with mock.patch.object(sessions.opencode_service, "message_page", side_effect=fetch):
            self.manager.refresh(self.sid)
        current = self.page()
        self.assertEqual("".join(texts(current["events"])), "askhello!")
        self.assertEqual(self.row["status"], "working")
        self.assertNotEqual(snapshot["generation"], current["generation"])
        self.assertGreater(current["last_seq"], snapshot["last_seq"])
        self.assertEqual(peer.get_nowait(), {"type": "resync"})
        with self.assertRaisesRegex(ValueError, "cursor"):
            self.page(1, snapshot["before"])

    def test_snapshot_prefix_can_span_the_websocket_cutover(self):
        def fetch(*args, **kwargs):
            self.service_event("text.started", assistantMessageID="a")
            self.service_event("text.delta", assistantMessageID="a", delta="a")
            return [{"type": "assistant", "id": "a", "content": [{"type": "text", "text": "abc"}]}], ""

        with mock.patch.object(sessions.opencode_service, "message_page", side_effect=fetch):
            self.manager.refresh(self.sid)
        self.service_event("text.delta", assistantMessageID="a", delta="bcd")
        self.service_event("text.ended", assistantMessageID="a", text="abcd")
        self.assertEqual("".join(texts(self.page()["events"])), "abcd")

    def test_request_during_sync_stays_actionable_and_invalidates_swap(self):
        self.emit(message("old"))
        peer = self.manager.subscribe(self.sid)

        def fetch(*args, **kwargs):
            self.manager.handle_service_event("opencode", {
                "type": "permission.asked", "data": {"sessionID": "upstream", "id": "approval"},
            })
            self.assertEqual(peer.get_nowait()["type"], "permission_request")
            return [{"type": "user", "id": "m", "text": "stale"}], ""

        with mock.patch.object(sessions.opencode_service, "message_page", side_effect=fetch):
            with self.assertRaisesRegex(ValueError, "changed during refresh"):
                self.manager.refresh(self.sid)
        self.assertEqual(self.row["status"], "waiting")
        self.assertEqual(self.manager.public_session(self.row)["pending"][0]["request_id"], "approval")
        self.assertEqual(texts(self.page()["events"]), ["old"])
        self.assertNotIn("approval", json.dumps(self.page()))

    def test_failed_service_swap_keeps_old_file_and_drains_buffer(self):
        self.emit(message("old"))
        snapshot = self.page()
        self.row["history_cursor"] = "before"

        def fetch(*args, **kwargs):
            self.service_event("inbox.enqueued", inboxID="m", item={"type": "user", "payload": {"text": "live"}})
            return [{"type": "user", "id": "m", "text": "live"}], "after"

        replace = os.replace

        def fail_swap(source, target):
            if target.endswith(".jsonl"):
                raise OSError("swap failed")
            replace(source, target)

        with mock.patch.object(sessions.opencode_service, "message_page", side_effect=fetch), \
                mock.patch.object(os, "replace", side_effect=fail_swap):
            with self.assertRaisesRegex(OSError, "swap failed"):
                self.manager.refresh(self.sid)
        self.assertEqual(self.row["history_cursor"], "before")
        self.assertEqual(self.page()["generation"], snapshot["generation"])
        self.assertEqual(texts(self.page()["events"]), ["old", "live"])
        self.assertNotIn(self.sid, self.manager._refreshing)

    def test_ws_resync_terminates_without_ready_or_stale_events(self):
        with mock.patch.dict(os.environ, AGENT_HARNESS_DATA_DIR=self.manager.data_dir), \
                mock.patch.object(sessions.SessionManager, "_ensure_running_service_mcp"), \
                mock.patch.object(sessions.SessionManager, "_ensure_service_watch"):
            import server
        with mock.patch.object(server, "manager", self.manager), mock.patch.object(server, "ws_send") as send:
            handler = mock.Mock()
            server.Handler.stream_events(handler, self.sid, "0", "expired")
            self.assertEqual([json.loads(call.args[1]) for call in send.call_args_list], [{"type": "resync"}])
            self.assertNotIn(self.sid, self.manager.subscribers)
