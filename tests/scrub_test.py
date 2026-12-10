import os
import shutil
import tempfile
import unittest

from support import ROOT, find_bash, git, run

SCRIPT = os.path.join(ROOT, "scripts", "scrub-check.sh")
WORD = "zebracorn"


class ScrubTest(unittest.TestCase):
    """scripts/scrub-check.sh against throwaway repositories."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Tester")
        git(self.repo, "config", "user.email", "tester@example.invalid")
        git(self.repo, "config", "commit.gpgsign", "false")
        self.words = os.path.join(self.tmp, "words")
        self.write_words(f"# private\n\n{WORD}\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_words(self, text, newline="\n"):
        with open(self.words, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)

    def commit(self, name, text, message="Add a file", author=None):
        path = os.path.join(self.repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        git(self.repo, "add", "-A")
        extra = ["--author", author] if author else []
        git(self.repo, "commit", "-q", "-m", message, *extra)

    def scrub(self, words=None):
        return run([find_bash(), SCRIPT, words or self.words], cwd=self.repo)

    def assertCode(self, code, result):
        self.assertEqual(code, result.returncode, result.stdout + result.stderr)

    def test_a_clean_repository_passes(self):
        self.commit("README.md", "nothing private here\n")
        result = self.scrub()
        self.assertCode(0, result)
        self.assertIn("no listed word", result.stdout)

    def test_a_word_in_a_file_fails(self):
        self.commit("README.md", f"made by {WORD}\n")
        self.assertCode(1, self.scrub())

    def test_a_word_matches_whole_words_only(self):
        self.commit("README.md", f"{WORD}s and pre{WORD}\n")
        self.assertCode(0, self.scrub())

    def test_a_word_in_a_file_name_fails(self):
        self.commit(f"modules/{WORD}/README.md", "x\n")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("file names", result.stderr)

    def test_a_word_in_a_commit_message_fails(self):
        self.commit("README.md", "x\n", message=f"Notes for {WORD}")
        self.assertCode(1, self.scrub())

    def test_a_word_in_the_author_fails(self):
        self.commit("README.md", "x\n", author=f"Someone <{WORD}@example.invalid>")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("authors and committers", result.stderr)

    def test_a_word_removed_again_in_unpushed_history_fails(self):
        self.commit("README.md", f"{WORD}\n")
        self.commit("README.md", "clean now\n")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("unpushed commits", result.stderr)

    def test_history_already_on_the_remote_is_not_searched_again(self):
        self.commit("README.md", f"{WORD}\n")
        self.commit("README.md", "clean now\n")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit("other.md", "more\n")
        self.assertCode(0, self.scrub())

    def test_a_list_with_windows_line_endings_still_matches(self):
        self.write_words(f"{WORD}\nanother\n", newline="\r\n")
        self.commit("README.md", f"by {WORD}\n")
        self.assertCode(1, self.scrub())

    def test_blanks_around_a_word_in_the_list_do_not_turn_it_off(self):
        self.write_words(f"  {WORD} \t\n")
        self.commit("README.md", f"by {WORD}\n")
        self.assertCode(1, self.scrub())

    def test_a_word_in_the_committer_only_fails(self):
        self.commit("README.md", "x\n")
        result = run(["git", "-c", f"user.name={WORD}", "commit", "-q", "--amend", "--no-edit"], cwd=self.repo)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertCode(1, self.scrub())

    def test_it_searches_the_whole_repository_from_a_subfolder(self):
        self.commit("top.md", f"{WORD}\n")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit("sub/clean.md", "x\n")
        result = run([find_bash(), SCRIPT, self.words], cwd=os.path.join(self.repo, "sub"))
        self.assertCode(1, result)

    def test_a_word_added_in_a_merge_resolution_fails(self):
        # The word exists only in the first merge's own resolution; the second merge takes the other
        # side's file, so no ordinary diff ever shows the word. Only a combined diff does.
        self.commit("README.md", "base\n")
        git(self.repo, "checkout", "-q", "-b", "side")
        self.commit("README.md", "side\n")
        git(self.repo, "checkout", "-q", "main")
        self.commit("README.md", "main\n")
        git(self.repo, "branch", "later")
        run(["git", "merge", "-q", "side"], cwd=self.repo)  # conflicts on purpose
        with open(os.path.join(self.repo, "README.md"), "w", encoding="utf-8", newline="\n") as f:
            f.write(f"{WORD}\n")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-q", "--no-edit")
        git(self.repo, "checkout", "-q", "later")
        self.commit("README.md", "final\n")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "merge", "-q", "--no-edit", "-X", "theirs", "later")
        with open(os.path.join(self.repo, "README.md"), encoding="utf-8") as f:
            self.assertEqual("final\n", f.read())
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("unpushed commits", result.stderr)

    def test_a_word_only_in_the_index_fails(self):
        self.commit("README.md", "clean\n")
        path = os.path.join(self.repo, "README.md")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"{WORD}\n")
        git(self.repo, "add", "README.md")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("clean\n")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("staged files", result.stderr)

    def test_a_non_ascii_word_in_a_file_name_fails(self):
        # git escapes non-ASCII bytes in names by default, which would hide a word like this one.
        self.write_words("zebrâcorn\n")
        self.commit("docs/zebrâcorn.md", "x\n")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("file names", result.stderr)

    def test_a_word_in_a_binary_file_removed_before_the_push_fails(self):
        path = os.path.join(self.repo, "blob.bin")
        with open(path, "wb") as f:
            f.write(b"\x00\x01" + WORD.encode() + b"\x00\x02")
        git(self.repo, "add", "blob.bin")
        git(self.repo, "commit", "-q", "-m", "Add a blob")
        git(self.repo, "rm", "-q", "blob.bin")
        git(self.repo, "commit", "-q", "-m", "Remove the blob")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("unpushed commits", result.stderr)

    def test_commits_only_another_remote_has_are_still_searched(self):
        self.commit("README.md", f"{WORD}\n")
        self.commit("README.md", "clean now\n")
        git(self.repo, "update-ref", "refs/remotes/mirror/main", "HEAD")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("unpushed commits", result.stderr)
        result = run([find_bash(), SCRIPT, self.words], cwd=self.repo, env={"SCRUB_REMOTE": "mirror"})
        self.assertCode(0, result)

    def test_a_remote_name_that_is_not_one_fails_with_2(self):
        self.commit("README.md", "x\n")
        result = run([find_bash(), SCRIPT, self.words], cwd=self.repo, env={"SCRUB_REMOTE": "origin; x"})
        self.assertCode(2, result)

    @unittest.skipIf(os.name == "nt", "Windows file names cannot hold a tab; CI runs this on Linux")
    def test_a_tab_next_to_a_word_in_a_file_name_does_not_hide_it(self):
        self.commit(f"docs/a\t{WORD}.md", "x\n")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        result = self.scrub()
        self.assertCode(1, result)
        self.assertIn("file names", result.stderr)

    def test_an_empty_or_unreadable_list_fails_with_2(self):
        self.commit("README.md", "x\n")
        self.write_words("# only a comment\n\n")
        self.assertCode(2, self.scrub())
        self.assertCode(2, self.scrub(os.path.join(self.tmp, "missing")))

    def test_a_repository_without_commits_checks_files_only(self):
        with open(os.path.join(self.repo, "a.md"), "w", encoding="utf-8") as f:
            f.write(f"{WORD}\n")
        git(self.repo, "add", "a.md")
        self.assertCode(1, self.scrub())


if __name__ == "__main__":
    unittest.main()
