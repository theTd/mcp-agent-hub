import json
import os
import tempfile
import unittest
from pathlib import Path

from model_discovery import parse_qoder_model_list
from qoder_trust import apply_qoder_pretrust
from session_manager import parse_qoder_approval_prompt


class QoderEngineTests(unittest.TestCase):
    def test_model_list_skips_header_and_warnings(self):
        out = "Warning: no models available for your account.\nMODEL\nAuto\nQwen4-Max\n\nFast\nAuto\n"
        self.assertEqual(parse_qoder_model_list(out), ["Auto", "Qwen4-Max", "Fast"])

    def test_permission_panel_maps_qoder_four_rows(self):
        panel = "\n".join((
            " Permission Required",
            "────────────────────────────────────────",
            " Tool: Bash",
            "",
            " Remove a file",
            " Command: rm -f remove-me.txt",
            "",
            " Allow this command to run?",
            "",
            "  ❯ 1. Allow once",
            '    2. Always allow "rm" for future sessions [local]',
            "    3. Reject and type something",
            "    4. No",
        ))
        parsed = parse_qoder_approval_prompt(panel)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["command"], "rm -f remove-me.txt")
        self.assertEqual(parsed["reason"], "Remove a file")
        self.assertEqual(parsed["header"], "Allow this command to run?")
        self.assertEqual([(o["key"], o["action"]) for o in parsed["options"]],
                         [("1", "approve_once"), ("2", "approve_session"), ("4", "deny")])
        self.assertTrue(parsed["options"][1]["persists"])

    def test_pretrust_adds_cwd_and_keeps_settings(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            cfg = root / "qoder-cfg"
            work = root / "work"
            cfg.mkdir()
            work.mkdir()
            settings = cfg / "settings.json"
            settings.write_text(json.dumps({
                "security": {"auth": {"selectedType": "qoder-browser"}},
                "permissions": {"trustDirectories": [str(root)]},
            }, indent=2), encoding="utf-8")
            outcome = apply_qoder_pretrust(
                {"cwd": str(work), "args": [], "env": {}},
                profile_config_dir=str(cfg),
                forbidden=(str(root / "data"),),
            )
            self.assertTrue(outcome["changed"])
            saved = json.loads(settings.read_text(encoding="utf-8"))
            self.assertEqual(saved["security"]["auth"]["selectedType"], "qoder-browser")
            trusted = saved["permissions"]["trustDirectories"]
            self.assertIn(os.path.normcase(os.path.realpath(work)), {os.path.normcase(x) for x in trusted})
            self.assertTrue(settings.with_name("settings.json.bak").is_file())
            again = apply_qoder_pretrust({"cwd": str(work), "args": [], "env": {}},
                                         profile_config_dir=str(cfg))
            self.assertFalse(again["changed"])

    def test_pretrust_refuses_home_and_honors_off_switch(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            cfg = Path(tmp) / "qoder-cfg"
            cfg.mkdir()
            outcome = apply_qoder_pretrust({"cwd": str(Path.home()), "args": [], "env": {}},
                                           profile_config_dir=str(cfg))
            self.assertFalse(outcome["changed"])
            work = Path(tmp) / "work"
            work.mkdir()
            skipped = apply_qoder_pretrust(
                {"cwd": str(work), "args": [], "env": {"HUB_QODER_PRETRUST": "0"}},
                profile_config_dir=str(cfg),
            )
            self.assertFalse(skipped["changed"])
            self.assertIn("HUB_QODER_PRETRUST", skipped.get("skipped", ""))


if __name__ == "__main__":
    unittest.main()
