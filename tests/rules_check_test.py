"""scripts/rules-check.sh stages the rules with the example settings' values in a temporary folder,
and never writes in the repository, also when that folder cannot be made. Docker is a stand-in that
copies what it was given to check, so the test needs neither Docker nor promtool."""
import os
import shutil
import tempfile
import unittest

from support import ROOT, find_bash, run

# Copies the folder it was handed as /repo to $CAPTURE.
FAKE_DOCKER = """#!/usr/bin/env bash
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-v" ]; then
    src="${2%:/repo:ro}"
    mkdir -p "$CAPTURE" && cp -R "$src/." "$CAPTURE/"
    shift
  fi
  shift
done
exit 0
"""


class RulesCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        for part in ("platformctl", "modules", "scripts"):
            shutil.copytree(os.path.join(ROOT, part), os.path.join(self.repo, part),
                            ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(self.repo, "config"))
        shutil.copy(os.path.join(ROOT, "config", "platform.example.toml"), os.path.join(self.repo, "config"))
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "docker"), "w", encoding="utf-8", newline="\n") as f:
            f.write(FAKE_DOCKER)
        os.chmod(os.path.join(self.bin, "docker"), 0o755)
        self.capture = os.path.join(self.tmp, "capture")
        self.rules = os.path.join(self.repo, "modules", "telemetry", "base", "rules.json")
        with open(self.rules, encoding="utf-8") as f:
            self.original = f.read()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def check(self, tmpdir):
        bash = find_bash()
        # The fake docker comes first on PATH; bash's own folder keeps cp and mktemp reachable.
        path = os.pathsep.join([self.bin, os.path.dirname(bash), os.environ.get("PATH", "")])
        return run([bash, "scripts/rules-check.sh"], cwd=self.repo,
                   env={"PATH": path, "TMPDIR": tmpdir, "CAPTURE": self.capture})

    def source_unchanged(self):
        with open(self.rules, encoding="utf-8") as f:
            self.assertEqual(f.read(), self.original)
        self.assertIn("${PLATFORM_SLO_AVAILABILITY}", self.original)

    def test_promtool_reads_a_substituted_copy_and_the_repository_is_untouched(self):
        result = self.check(self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(self.capture, "modules", "telemetry", "base", "rules.json"), encoding="utf-8") as f:
            staged = f.read()
        self.assertIn("vector(0.995)", staged)
        self.assertIn('le=\\"2.5\\"', staged)
        self.assertNotIn("${", staged)
        self.assertTrue(os.path.isfile(os.path.join(self.capture, "modules", "telemetry", "tests", "rules-test.yml")))
        self.source_unchanged()
        # Its temporary folders are gone.
        self.assertEqual(sorted(os.listdir(self.tmp)), ["bin", "capture", "repo"])

    def test_a_temporary_folder_that_is_not_new_is_left_alone(self):
        """A mktemp that names a folder already in use (here the copied repository) stops the check,
        and nothing in that folder is removed or written: the script removes only what it made."""
        with open(os.path.join(self.bin, "mktemp"), "w", encoding="utf-8", newline="\n") as f:
            f.write('#!/usr/bin/env bash\npwd\n')
        os.chmod(os.path.join(self.bin, "mktemp"), 0o755)
        result = self.check(self.tmp)
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "scripts", "rules-check.sh")))
        self.source_unchanged()
        self.assertFalse(os.path.exists(self.capture))
        self.assertEqual(result.returncode, 1)
        self.assertIn("is not a new, empty folder outside the repository", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "rules-check")))

    def test_an_existing_folder_of_the_same_name_is_never_used(self):
        """The script's own folder is made with mkdir, so one already there stops the check and
        keeps its files."""
        held = os.path.join(self.tmp, "held")
        os.makedirs(os.path.join(held, "rules-check"))
        with open(os.path.join(held, "rules-check", "keep"), "w", encoding="utf-8") as f:
            f.write("mine\n")
        with open(os.path.join(self.bin, "mktemp"), "w", encoding="utf-8", newline="\n") as f:
            f.write(f'#!/usr/bin/env bash\necho "{held.replace(os.sep, "/")}"\n')
        os.chmod(os.path.join(self.bin, "mktemp"), 0o755)
        result = self.check(self.tmp)
        with open(os.path.join(held, "rules-check", "keep"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "mine\n")
        self.source_unchanged()
        self.assertEqual(result.returncode, 1)
        self.assertIn("rules-check: could not create a temporary folder", result.stderr)

    def test_no_temporary_folder_stops_the_check_before_anything_is_written(self):
        result = self.check(os.path.join(self.tmp, "missing", "folder"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("rules-check: could not create a temporary folder", result.stderr)
        self.assertFalse(os.path.exists(self.capture))
        self.source_unchanged()


if __name__ == "__main__":
    unittest.main()
