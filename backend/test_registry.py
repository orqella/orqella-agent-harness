"""Registry validation and driver resolution tests."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import registry
from sessions import SessionManager


class RegistryTests(unittest.TestCase):
    def test_first_launch_seed_and_unavailable_choice_survive_restart(self):
        with tempfile.TemporaryDirectory() as root, mock.patch("opencode_service.healthy", return_value=False):
            first = SessionManager(root, {"default_harness": "codex"})
            try:
                saved = first.registry_value()
                self.assertEqual(saved["default"], "codex")
                saved["harnesses"].append({"id": "mine", "command": "absent-optional-harness"})
                saved["default"] = "mine"
                committed = first.set_registry(saved)
            finally:
                first.close()
            again = SessionManager(root, {"default_harness": "gemini"})
            try:
                with mock.patch.object(registry.subprocess, "run") as run:
                    self.assertEqual(again.registry_value()["default"], "mine")
                    inventory = again.harnesses()
                    run.assert_not_called()
                self.assertEqual(inventory["default"], "mine")
                self.assertFalse(next(row for row in inventory["harnesses"] if row["id"] == "mine")["installed"])
                with self.assertRaises(registry.RegistryConflict):
                    again.set_registry(committed)
                current = again.registry_value()
                with mock.patch.object(again.store, "write_json", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        again.set_registry(dict(current, default="gemini", save_id="a" * 32))
                self.assertEqual(again.registry_value(), current)
            finally:
                again.close()

    def test_explicit_probe_only_uses_host_environment(self):
        with mock.patch.dict(os.environ, {"ORQELLA_HOST_HOME": "/example", "ORQELLA_MODULE_TOKEN": "fixture"}), \
             mock.patch.object(registry.subprocess, "run", return_value=mock.Mock(stdout="v1", stderr="", returncode=0)) as run:
            self.assertEqual(registry.probe({"command": sys.executable})["version"], "v1")
        env = run.call_args.kwargs["env"]
        self.assertFalse(any(key.startswith("ORQELLA_") for key in env))
        self.assertEqual(env["HOME"], "/example")

    def test_default_registry_is_normalized(self):
        value = registry.normalize(registry.default_registry())
        ids = [entry["id"] for entry in value["harnesses"]]
        self.assertEqual(ids, ["opencode", "claude", "codex", "gemini", "copilot", "custom"])
        self.assertEqual(value["default"], "opencode")
        self.assertEqual(value["landing"], "orqella")
        self.assertEqual(value["harnesses"][0]["kind"], "acp")

    def test_builtin_harnesses_expose_web_and_terminal_destinations(self):
        value = registry.normalize(registry.default_registry())
        opencode = next(entry for entry in value["harnesses"] if entry["id"] == "opencode")
        copilot = next(entry for entry in value["harnesses"] if entry["id"] == "copilot")
        self.assertEqual(opencode["tui"], {"command": "opencode", "args": []})
        self.assertEqual(copilot["args"], ["--acp"])
        self.assertEqual(copilot["tui"]["command"], "copilot")
        self.assertIsNone(copilot["web"])

    def test_landing_accepts_only_available_destinations(self):
        registry_value = registry.normalize(
            {
                "landing": "opencode:web",
                "harnesses": [
                    {
                        "id": "opencode",
                        "kind": "acp",
                        "command": "opencode",
                        "args": ["acp"],
                        "tui": {"command": "opencode", "args": []},
                    },
                ],
            }
        )
        self.assertEqual(registry_value["landing"], "opencode:web")
        registry_value["landing"] = "opencode:tui"
        self.assertEqual(registry.normalize(registry_value)["landing"], "opencode:tui")
        for landing in ("opencode:desktop", "missing:tui", "opencode", ""):
            value = dict(registry_value, landing=landing)
            self.assertEqual(registry.normalize(value)["landing"], "orqella")

    def test_disabled_harness_cannot_be_a_landing(self):
        value = registry.normalize(
            {
                "landing": "opencode:tui",
                "harnesses": [
                    {
                        "id": "opencode",
                        "kind": "acp",
                        "command": "opencode",
                        "enabled": False,
                        "tui": {"command": "opencode"},
                    },
                ],
            }
        )
        self.assertEqual(value["landing"], "orqella")

    def test_missing_builtins_are_appended_for_older_registries(self):
        value = registry.normalize(
            {
                "default": "mine",
                "harnesses": [{"id": "mine", "command": "my-agent"}],
            }
        )
        ids = [entry["id"] for entry in value["harnesses"]]
        self.assertEqual(ids[0], "mine")
        self.assertIn("opencode", ids)
        self.assertIn("copilot", ids)
        self.assertEqual(value["default"], "mine")
        self.assertEqual(value["landing"], "orqella")

    def test_tui_normalization_and_opt_out(self):
        value = registry.normalize(
            {
                "harnesses": [
                    {"id": "one", "command": "one", "tui": "one-tui"},
                    {"id": "two", "command": "two", "tui": None},
                ]
            }
        )
        one = next(entry for entry in value["harnesses"] if entry["id"] == "one")
        two = next(entry for entry in value["harnesses"] if entry["id"] == "two")
        self.assertEqual(one["tui"], {"command": "one-tui", "args": []})
        self.assertIsNone(two["tui"])
        with self.assertRaisesRegex(registry.RegistryError, "tui args"):
            registry.normalize(
                {"harnesses": [{"id": "bad", "command": "bad", "tui": {"command": "bad", "args": [1]}}]}
            )

    def test_opencode_is_a_normal_acp_harness(self):
        value = registry.normalize(registry.default_registry())
        opencode = next(entry for entry in value["harnesses"] if entry["id"] == "opencode")
        self.assertEqual(opencode["kind"], "acp")
        self.assertEqual(opencode["command"], "opencode")
        self.assertEqual(opencode["args"], ["acp"])
        self.assertEqual(opencode["web"]["mount"], "opencode")
        self.assertEqual(opencode["web"]["handoff"], "opencode")
        self.assertEqual(opencode["transport"], "opencode")

    def test_builtin_web_default_is_filled_for_older_registries(self):
        value = registry.normalize(
            {
                "harnesses": [
                    {"id": "opencode", "kind": "acp", "command": "opencode", "args": ["acp"]},
                ],
                "default": "opencode",
            }
        )
        self.assertEqual(value["harnesses"][0]["web"]["mount"], "opencode")

    def test_builtin_transport_default_is_filled_for_older_registries(self):
        value = registry.normalize(
            {
                "harnesses": [
                    {"id": "opencode", "kind": "acp", "command": "opencode", "args": ["acp"]},
                ],
                "default": "opencode",
            }
        )
        self.assertEqual(value["harnesses"][0]["transport"], "opencode")

    def test_unknown_transport_is_rejected(self):
        with self.assertRaisesRegex(registry.RegistryError, "unknown transport"):
            registry.normalize(
                {"harnesses": [{"id": "x", "command": "x", "transport": "telepathy"}]}
            )

    def test_web_requires_a_mount(self):
        with self.assertRaisesRegex(registry.RegistryError, "web requires a mount"):
            registry.normalize(
                {"harnesses": [{"id": "x", "command": "x", "web": {"url": "http://127.0.0.1:1"}}]}
            )

    def test_builtin_kind_cannot_be_changed(self):
        value = registry.normalize(
            {
                "harnesses": [
                    {"id": "opencode", "kind": "exec", "command": "python3"},
                ],
                "default": "opencode",
            }
        )
        self.assertEqual(value["harnesses"][0]["kind"], "acp")

    def test_rejects_duplicate_ids(self):
        with self.assertRaisesRegex(registry.RegistryError, "duplicate"):
            registry.normalize(
                {
                    "harnesses": [
                        {"id": "one", "command": "x"},
                        {"id": "one", "command": "y"},
                    ]
                }
            )

    def test_rejects_unknown_kind_and_missing_command(self):
        with self.assertRaisesRegex(registry.RegistryError, "unknown kind"):
            registry.normalize({"harnesses": [{"id": "x", "kind": "tmux", "command": "x"}]})
        with self.assertRaisesRegex(registry.RegistryError, "needs a command"):
            registry.normalize({"harnesses": [{"id": "x", "command": "  "}]})

    def test_rejects_bad_ids(self):
        for bad in ("", " one", "UPPER!", "-leading"):
            with self.assertRaises(registry.RegistryError):
                registry.normalize({"harnesses": [{"id": bad, "command": "x"}]})

    def test_fallback_only_runs_when_allowed(self):
        entry = registry.normalize(
            {
                "harnesses": [
                    {
                        "id": "probe",
                        "command": "definitely-not-installed-adapter",
                        "fallback": {"command": "python3", "args": ["-c", "pass"]},
                    }
                ]
            }
        )["harnesses"][0]
        command, _args, reason = registry.resolve_command(entry, allow_fallback=False)
        self.assertIsNone(command)
        self.assertIn("not found", reason)
        command, args, source = registry.resolve_command(entry, allow_fallback=True)
        self.assertTrue(command)
        self.assertEqual(source, "fallback")
        self.assertEqual(args, ["-c", "pass"])

    def test_env_references_are_preserved_but_resolved_at_spawn(self):
        from acp import resolve_env_value

        os.environ["ORQELLA_TEST_ENV"] = "value"
        self.assertEqual(resolve_env_value("${ORQELLA_TEST_ENV}"), "value")
        self.assertEqual(resolve_env_value("$ORQELLA_TEST_ENV"), "value")
        self.assertIsNone(resolve_env_value("${ORQELLA_TEST_MISSING}"))

    def test_public_registry_includes_missing_fallbacks(self):
        value = registry.public_registry(registry.default_registry())
        opencode = next(entry for entry in value["harnesses"] if entry["id"] == "opencode")
        self.assertIsNone(opencode["fallback"])
        self.assertTrue(opencode["builtin"])
        self.assertTrue(opencode["enabled"])

    def test_probe_reports_missing_binary(self):
        result = registry.probe(
            {
                "id": "missing",
                "command": "definitely-not-installed-adapter",
                "kind": "acp",
                "args": [],
            }
        )
        self.assertFalse(result["installed"])
        self.assertIn("not found", result["error"])


if __name__ == "__main__":
    unittest.main()
