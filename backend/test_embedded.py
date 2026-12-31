"""Embedded TUI terminal and startup destination tests."""
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sessions import SessionManager


def tui_command(seconds="0.4"):
    return {
        "command": sys.executable,
        "args": ["-c", f"print('embedded-tui'); import time; time.sleep({seconds})"],
    }


class EmbeddedTerminalTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="agent-harness-embedded-")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace)
        self.manager = SessionManager(os.path.join(self.root, "data"), {})
        self.manager.host_home_dir = self.root
        self.manager.set_registry(
            {
                "revision": self.manager.registry_revision,
                "version": 1,
                "default": "tui",
                "landing": "tui:tui",
                "harnesses": [
                    {
                        "id": "tui",
                        "label": "TUI agent",
                        "kind": "acp",
                        "command": sys.executable,
                        "args": ["-c", "print('acp')"],
                        "tui": tui_command("0.8"),
                        "enabled": True,
                    },
                    {
                        "id": "other",
                        "label": "Other TUI",
                        "kind": "acp",
                        "command": sys.executable,
                        "args": ["-c", "print('acp')"],
                        "tui": tui_command("0.8"),
                        "enabled": True,
                    },
                    {
                        "id": "web",
                        "label": "Web agent",
                        "kind": "acp",
                        "command": sys.executable,
                        "args": ["-c", "print('acp')"],
                        "web": {"mount": "webby"},
                        "enabled": True,
                    },
                    {
                        "id": "plain",
                        "label": "Plain agent",
                        "kind": "acp",
                        "command": sys.executable,
                        "args": ["-c", "print('acp')"],
                        "enabled": True,
                    },
                ],
            }
        )

    def tearDown(self):
        self.manager.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_startup_reports_the_configured_tui(self):
        startup = self.manager.startup()
        self.assertEqual(startup["kind"], "tui")
        self.assertEqual(startup["landing"], "tui:tui")
        self.assertEqual(startup["harness"]["id"], "tui")
        self.assertEqual(startup["harness"]["tui"]["command"], sys.executable)

    def test_startup_reports_web_and_ignores_unavailable_targets(self):
        registry = self.manager.registry_value()
        registry["landing"] = "web:web"
        self.manager.set_registry(registry)
        startup = self.manager.startup()
        self.assertEqual(startup["kind"], "web")
        self.assertEqual(startup["harness"]["id"], "web")

        self.manager.registry["landing"] = "missing:tui"
        self.assertEqual(self.manager.startup()["kind"], "orqella")

        self.manager.registry["landing"] = "plain:tui"
        self.assertEqual(self.manager.startup()["kind"], "orqella")

    def test_embedded_reuses_a_running_session(self):
        first = self.manager.embedded.start("tui", self.workspace, 90, 25)
        self.assertTrue(first["created"])
        second = self.manager.embedded.start("tui", self.workspace, 100, 30)
        self.assertFalse(second["created"])
        self.assertEqual(first["session"]["id"], second["session"]["id"])
        session = self.manager.embedded.get(first["session"]["id"])
        self.assertIsNotNone(session)
        self.assertEqual(session.info()["cols"], 100)

    def test_embedded_falls_back_to_home_for_a_missing_folder(self):
        created = self.manager.embedded.start("tui", "/definitely/not/a/directory", 80, 24)
        self.assertEqual(created["session"]["cwd"], self.manager.host_home_dir)
        self.manager.embedded.close("tui")

    def test_embedded_rejects_missing_terminal_command(self):
        with self.assertRaisesRegex(ValueError, "no terminal command"):
            self.manager.embedded.start("plain", self.workspace)
        with self.assertRaisesRegex(ValueError, "not found on PATH"):
            registry = self.manager.registry_value()
            registry["harnesses"].append(
                {
                    "id": "missing",
                    "label": "Missing",
                    "kind": "acp",
                    "command": sys.executable,
                    "args": ["-c", "print('acp')"],
                    "tui": {"command": "definitely-not-a-tui", "args": []},
                    "enabled": True,
                }
            )
            self.manager.set_registry(registry)
            self.manager.embedded.start("missing", self.workspace)

    def test_embedded_harnesses_keep_independent_processes(self):
        first = self.manager.embedded.start("tui", self.workspace, 80, 24)
        second = self.manager.embedded.start("other", self.workspace, 80, 24)
        self.assertNotEqual(first["session"]["id"], second["session"]["id"])
        self.assertEqual(self.manager.embedded.get(first["session"]["id"]).status, "running")
        self.assertIsNotNone(self.manager.embedded.get(second["session"]["id"]))
        self.manager.embedded.close("other")
        self.assertEqual(self.manager.embedded.get(first["session"]["id"]).status, "running")

    def test_changed_destination_cannot_replace_a_running_tui(self):
        first = self.manager.embedded.start("tui", self.workspace, 80, 24)
        with self.assertRaisesRegex(ValueError, "restart it explicitly"):
            self.manager.embedded.start("tui", self.root, 80, 24)
        self.assertEqual(self.manager.embedded.get(first["session"]["id"]).status, "running")

    def test_embedded_process_output_and_exit(self):
        created = self.manager.embedded.start("tui", self.workspace, 80, 24)
        session_id = created["session"]["id"]
        session = self.manager.embedded.get(session_id)
        self.assertIsNotNone(session)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and session.info()["status"] == "running":
            time.sleep(0.05)
        self.assertIn(b"embedded-tui", bytes(session.buffer))
        self.assertEqual(session.info()["status"], "exited")
        self.assertTrue(self.manager.embedded.close("tui"))
        self.assertIsNone(self.manager.embedded.get(session_id))

    def test_embedded_accepts_terminal_input(self):
        registry = self.manager.registry_value()
        registry["harnesses"].append(
            {
                "id": "echo",
                "label": "Echo TUI",
                "kind": "acp",
                "command": sys.executable,
                "args": ["-c", "print('acp')"],
                "tui": {
                    "command": sys.executable,
                    "args": [
                        "-c",
                        "import sys; print('ready', flush=True); line=sys.stdin.readline(); print('got:'+line.strip(), flush=True); import time; time.sleep(0.2)",
                    ],
                },
                "enabled": True,
            }
        )
        self.manager.set_registry(registry)
        created = self.manager.embedded.start("echo", self.workspace, 80, 24)
        session = self.manager.embedded.get(created["session"]["id"])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and b"ready" not in bytes(session.buffer):
            time.sleep(0.05)
        session.write("hello\n")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and b"got:hello" not in bytes(session.buffer):
            time.sleep(0.05)
        self.assertIn(b"got:hello", bytes(session.buffer))


if __name__ == "__main__":
    unittest.main()
