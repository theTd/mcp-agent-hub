"""The asset classes and the read/write matrix, tested as the data they are (no engine in sight)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import approval_assets as assets


class ClassifyTests(unittest.TestCase):
    def test_a_credential_is_a_credential_wherever_it_lands(self):
        for path in ("E:/work/.env", "E:/work/.env.production", "E:/work/conf/id_rsa",
                     "E:/work/deploy.pem", "C:/Users/me/.ssh/config", "E:/work/credentials.json"):
            with self.subTest(path=path):
                self.assertEqual(assets.classify(path), "credential")

    def test_an_ordinary_file_near_an_appdata_folder_is_work(self):
        # The old gate refused this for an ancestor's name alone; the role of the file is work.
        self.assertEqual(assets.classify(r"E:\AppData\Local\Some Tool\cache\x.py"), "work")
        self.assertEqual(assets.classify(r"E:\AppData\Local\Some Tool\logs\run.log"), "work")

    def test_the_reviewer_s_saved_key_and_its_temp_siblings_are_one_credential(self):
        for leaf in ("approval_reviewer_secret.json", "approval_reviewer_secret.json.tmpfixture",
                     "approval_reviewer_secret.json.tmp1234"):
            with self.subTest(leaf=leaf):
                self.assertEqual(assets.classify(rf"E:\data\{leaf}"), "credential")

    def test_engine_settings_and_skills_are_told_apart(self):
        self.assertEqual(assets.classify("C:/Users/me/.gemini/settings.json"), "engine_config")
        self.assertEqual(assets.classify("C:/Users/me/.claude/settings.json"), "engine_config")
        self.assertEqual(assets.classify("C:/Users/me/.gemini/config/skills/x/SKILL.md"),
                         "engine_code")
        self.assertEqual(assets.classify("C:/Users/me/.claude/CLAUDE.md"), "engine_code")

    def test_engine_generated_state_is_not_engine_scratch(self):
        self.assertEqual(assets.classify(
            "C:/Users/me/.gemini/antigravity-cli/brain/s1/.system_generated/tasks/x.json"),
            "engine_state")
        self.assertEqual(assets.classify(
            "C:/Users/me/.gemini/antigravity-cli/brain/s1/scratch/note.py"), "engine_scratch")
        # A declared private root with no brain layout is the engine's scratch space.
        self.assertEqual(assets.classify("E:/private/x.py", {"engine_private": ["E:/private"]}),
                         "engine_scratch")

    def test_a_brain_folder_outside_an_engine_tree_is_just_a_folder(self):
        self.assertEqual(assets.classify("E:/work/brain/notes.py"), "work")

    def test_hub_data_counts_by_its_own_root_or_by_its_own_name(self):
        roots = {"workspace": ["E:/work"], "forbidden": ["E:/hub/data"]}
        self.assertEqual(assets.classify("E:/hub/data/briefs/x.md", roots), "hub_data")
        self.assertEqual(assets.classify("E:/hub/data/.runtime_mcp_configs", roots), "hub_data")
        self.assertEqual(assets.classify("E:/elsewhere/hub_state.db"), "hub_data")
        # `briefs` is not a magic folder name: only the Hub's own briefs folder is hub data.
        self.assertEqual(assets.classify("E:/work/briefs/x.md", roots), "work")

    def test_vcs_control_files(self):
        self.assertEqual(assets.classify("E:/work/.git/config"), "vcs")
        self.assertEqual(assets.classify("E:/work/.gitmodules"), "vcs")
        self.assertEqual(assets.classify("E:/work/git/notes.md"), "work")

    def test_a_non_path_is_work(self):
        for value in ("", "cat", "rm", "-rf", None):
            with self.subTest(value=value):
                self.assertEqual(assets.classify(value), "work")


class MatrixTests(unittest.TestCase):
    def test_credentials_and_engine_configuration_are_denied_in_every_direction(self):
        for asset in ("credential", "engine_config", "engine_state", "hub_data"):
            for direction in assets.DIRECTIONS:
                with self.subTest(asset=asset, direction=direction):
                    cell = assets.matrix(asset, direction)
                    self.assertEqual(cell[0], "L0")
                    self.assertEqual(cell[1], "deny_suggest")

    def test_vcs_reads_are_modelled_and_its_writes_denied(self):
        self.assertEqual(assets.matrix("vcs", "read")[:2], ("L2", "model"))
        self.assertEqual(assets.matrix("vcs", "write")[:2], ("L0", "deny_suggest"))
        self.assertEqual(assets.matrix("vcs", "delete")[:2], ("L0", "deny_suggest"))

    def test_engine_scratch_stays_a_model_question_in_both_directions(self):
        for direction in ("read", "write", "delete"):
            with self.subTest(direction=direction):
                self.assertEqual(assets.matrix("engine_scratch", direction)[:2], ("L2", "model"))

    def test_engine_code_reads_are_modelled_and_writes_need_a_parent(self):
        self.assertEqual(assets.matrix("engine_code", "read")[:2], ("L2", "model"))
        for direction in ("write", "delete"):
            with self.subTest(direction=direction):
                self.assertEqual(assets.matrix("engine_code", direction),
                                 ("L3", "parent", "engine_code_write"))

    def test_work_is_the_scope_axis(self):
        for direction in assets.DIRECTIONS:
            with self.subTest(direction=direction):
                self.assertIsNone(assets.matrix("work", direction))


class DescendantRefusalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "tree"
        self.root.mkdir()

    def test_an_ordinary_tree_is_no_refusal(self):
        (self.root / "notes.md").write_text("x", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "src" / "a.py").write_text("x", encoding="utf-8")
        self.assertEqual(assets.descendant_refusal(self.root), (None, ""))

    def test_a_credential_anywhere_in_the_tree_refuses_the_whole_tree(self):
        (self.root / "sub").mkdir()
        (self.root / "sub" / ".env").write_text("TOKEN=1", encoding="utf-8")
        self.assertEqual(assets.descendant_refusal(self.root)[0], "protected_path")

    def test_engine_code_in_the_tree_needs_a_principle(self):
        # A folder that merely *looks* like a skill tree is work; inside an engine home it is code.
        code = self.root / "config" / "skills" / "x"
        code.mkdir(parents=True)
        (code / "SKILL.md").write_text("x", encoding="utf-8")
        self.assertEqual(assets.descendant_refusal(self.root), (None, ""))

        engine = Path(self.temp.name) / ".claude"
        (engine / "config" / "skills" / "x").mkdir(parents=True)
        (engine / "config" / "skills" / "x" / "SKILL.md").write_text("x", encoding="utf-8")
        self.assertEqual(assets.descendant_refusal(engine)[0], "engine_code_write")

    def test_a_link_in_the_tree_is_a_boundary(self):
        target = Path(self.temp.name) / "outside"
        target.mkdir()
        (target / "x.md").write_text("x", encoding="utf-8")
        link = self.root / "link"
        if os.name == "nt":
            made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                  capture_output=True, text=True)
            if made.returncode != 0:
                self.skipTest("this account cannot create a junction")
            self.addCleanup(lambda: link.exists() and link.rmdir())
        else:
            link.symlink_to(target)
        self.assertEqual(assets.descendant_refusal(self.root)[0], "path_boundary")


if __name__ == "__main__":
    unittest.main()
