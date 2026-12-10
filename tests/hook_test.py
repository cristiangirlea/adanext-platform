import json
import os
import shutil
import tempfile
import unittest

from support import ROOT, find_bash, run

HOOK = os.path.join(ROOT, ".claude", "hooks", "lint-after-edit.sh")


class LintHookTest(unittest.TestCase):
    """.claude/hooks/lint-after-edit.sh, run as Claude Code runs it: JSON on stdin."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        for part in ("platformctl", "config", os.path.join("tests", "fixtures")):
            shutil.copytree(os.path.join(ROOT, part), os.path.join(self.tmp, part),
                            ignore=shutil.ignore_patterns("__pycache__", "*.local.toml"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def hook(self, file_path, content=""):
        payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": file_path, "new_string": content}})
        return run([find_bash(), HOOK], cwd=self.tmp, stdin=payload, env={"CLAUDE_PROJECT_DIR": self.tmp})

    def break_fixture(self):
        os.remove(os.path.join(self.tmp, "tests", "fixtures", "modules", "sample", "README.md"))

    def test_an_unrelated_file_is_ignored_even_when_its_text_mentions_modules(self):
        self.break_fixture()
        text = "edit tests/fixtures/modules/sample/ and platformctl/contract.py and config/platform.example.toml"
        result = self.hook(os.path.join(self.tmp, "AGENTS.md"), text)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_a_module_edit_with_a_broken_contract_is_reported(self):
        self.break_fixture()
        result = self.hook(os.path.join(self.tmp, "tests", "fixtures", "modules", "sample", "module.toml"))
        self.assertEqual(2, result.returncode)
        self.assertIn("README.md is missing", result.stderr)

    def test_a_windows_style_path_is_matched(self):
        self.break_fixture()
        windows_path = "E:\\checkout\\modules\\gateway\\module.toml"
        self.assertEqual(2, self.hook(windows_path).returncode)

    def test_a_module_edit_with_a_good_contract_passes(self):
        result = self.hook(os.path.join(self.tmp, "platformctl", "settings.py"))
        self.assertEqual(0, result.returncode, result.stderr)

    def test_input_that_is_not_json_is_reported_not_passed(self):
        result = run([find_bash(), HOOK], cwd=self.tmp, stdin="not json", env={"CLAUDE_PROJECT_DIR": self.tmp})
        self.assertEqual(2, result.returncode)
        self.assertIn("the contract was not checked", result.stderr)

    def test_a_project_folder_that_cannot_be_entered_is_reported(self):
        missing = os.path.join(self.tmp, "gone")
        payload = json.dumps({"tool_input": {"file_path": os.path.join(missing, "modules", "x", "module.toml")}})
        result = run([find_bash(), HOOK], cwd=self.tmp, stdin=payload, env={"CLAUDE_PROJECT_DIR": missing})
        self.assertEqual(2, result.returncode)
        self.assertIn("cannot enter the project folder", result.stderr)


if __name__ == "__main__":
    unittest.main()
