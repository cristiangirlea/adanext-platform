"""Verify complete, exact snapshots before the operator accepts an application addition."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from platformctl import proposal, review
from platformctl.common import Invalid
from support import ROOT, run


CONFIG = Path(ROOT, "config")
LATEST = (CONFIG / "registry.example.toml").read_text(encoding="utf-8")
CANDIDATE = proposal.propose(CONFIG / "request.example.toml", CONFIG / "routes.example.toml") + "\n"
COMBINED = LATEST + "\n" + CANDIDATE


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="private review ")))
        self.paths = {key: self.folder / (key + ".toml") for key in ("latest", "candidate", "combined")}
        self.saved = self.folder / "private record.json"
        for path, text in zip(self.paths.values(), (LATEST, CANDIDATE, COMBINED)):
            path.write_bytes(text.encode())
        self.args = [arg for role, path in self.paths.items() for arg in ("--" + role, path)]

    def cli(self, operation, *args, status=0):
        before = {p: p.read_bytes() for p in self.folder.iterdir()}
        result = run([sys.executable, "-EB", "-m", "platformctl", "registry", operation, *args], cwd=ROOT)
        self.assertEqual({p: p.read_bytes() for p in self.folder.iterdir()}, before)
        self.assertEqual(result.returncode, status, result.stderr)
        if status:
            self.assertEqual(result.stdout, "")
            self.assertNotIn("private", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            if status == 1:
                self.assertEqual(len(result.stderr.splitlines()), 1)
            return result.stderr
        self.assertEqual(result.stderr, "")
        return result.stdout

    def verify(self, status=0):
        return self.cli("verify", *self.args, "--record", self.saved, status=status)

    def test_fixed_version_one_record(self):
        # Fixed ASCII bytes, no final newlines. Digests calculated independently with .NET SHA256.
        row = (b'{company="acme", application="notes", environment="test", team="docs", '
               b'technical_owner="owner", data_classification="internal", requests_per_minute=1, '
               b'tokens_per_minute=10, allowed_aliases=["a"], routes={a={provider="p", deployment="d"}}}')
        new = row.replace(b"notes", b"guide")
        self.paths["latest"].write_bytes(b"application = [" + row + b"]")
        self.paths["candidate"].write_bytes(b"application = [" + new + b"]")
        self.paths["combined"].write_bytes(b"application = [" + row + b", " + new + b"]")
        expected = ('{"sha256": {"candidate": "e473325986ea356b82378cebbe53cd3ce73d9e995cf37f4034a3cf53adde2341", '
                    '"combined": "05ccb35449d59b9f056ff7371b4c001b75cf499d149f3bf0259912a03bfa8bc3", '
                    '"latest": "92bbc923db8a4e6d9aed603ffb493085768bdc358597bf75506129f81c2b96ce"}, '
                    '"version": 1}\n')
        self.assertEqual(self.cli("record", *self.args), expected)
        self.saved.write_bytes(expected.encode("ascii"))
        self.verify()

    def test_candidate_budget_boundaries(self):
        def set_limits(requests, tokens):
            text = CANDIDATE.replace("requests_per_minute = 30", f"requests_per_minute = {requests}")
            text = text.replace("tokens_per_minute = 12000", f"tokens_per_minute = {tokens}")
            self.paths["candidate"].write_bytes(text.encode())
            self.paths["combined"].write_bytes((LATEST + "\n" + text).encode())

        limit = (1 << 53) - 1
        set_limits(limit, limit)
        self.saved.write_bytes(self.cli("record", *self.args).encode())
        self.verify()
        for pair in ((limit + 1, limit), (limit, limit + 1)):
            set_limits(*pair)
            self.assertIn("budgets", self.cli("record", *self.args, status=1))
            self.assertIn("budgets", self.verify(1))

    def test_reordered_table_keys_need_a_new_record(self):
        self.saved.write_bytes(self.cli("record", *self.args).encode())
        keys = 'company = "acme"\napplication = "guide"'
        self.assertIn(keys, COMBINED)
        updated = COMBINED.replace(keys, 'application = "guide"\ncompany = "acme"')
        self.paths["combined"].write_bytes(updated.encode())
        self.assertIn("record does not match", self.verify(1))
        self.saved.write_bytes(self.cli("record", *self.args).encode())
        self.verify()

    def test_exact_record_and_line_endings(self):
        text = self.cli("record", *self.args)
        self.assertEqual(self.cli("record", *self.args), text)
        hashes = {role: hashlib.sha256(path.read_bytes()).hexdigest() for role, path in self.paths.items()}
        self.assertEqual(text, json.dumps({"version": 1, "sha256": hashes}, sort_keys=True) + "\n")
        for ending in (b"", b"\n", b"\r\n"):
            self.saved.write_bytes(text.rstrip().encode() + ending)
            self.assertEqual(self.verify(), "Registry addition matches the review record.\n")

    def test_parse_and_hash_one_snapshot_per_role(self):
        original = open
        with patch.object(review, "open", wraps=original, create=True) as reader:
            text = review.record(*self.paths.values())
        self.assertEqual([call.args for call in reader.call_args_list], [(p, "rb") for p in self.paths.values()])
        self.assertEqual(text + "\n", self.cli("record", *self.args))

    def test_reordered_rows_and_aliases_need_their_own_record(self):
        self.saved.write_text(self.cli("record", *self.args), encoding="utf-8")
        reordered = CANDIDATE + "\n" + LATEST.replace('["summary", "draft"]', '["draft", "summary"]')
        self.paths["combined"].write_bytes(reordered.encode())
        self.assertIn("record does not match", self.verify(1))
        self.saved.write_text(self.cli("record", *self.args), encoding="utf-8")
        self.verify()

    def test_each_digest_matters_even_for_a_comment(self):
        self.saved.write_text(self.cli("record", *self.args), encoding="utf-8")
        for role, path in self.paths.items():
            with self.subTest(role=role):
                original = path.read_bytes()
                path.write_bytes(b"# private change\n" + original)
                self.assertIn("record does not match", self.verify(1))
                path.write_bytes(original)

    def test_verify_rechecks_addition_even_with_matching_digests(self):
        self.paths["combined"].write_bytes(COMBINED.replace("draft-test", "private").encode())
        hashes = {role: hashlib.sha256(path.read_bytes()).hexdigest() for role, path in self.paths.items()}
        self.saved.write_text(json.dumps({"version": 1, "sha256": hashes}, sort_keys=True), encoding="utf-8")
        self.assertIn("preserve", self.verify(1))

    def test_matching_edit_to_candidate_and_combined_needs_new_review(self):
        self.saved.write_text(self.cli("record", *self.args), encoding="utf-8")
        for key in ("candidate", "combined"):
            path = self.paths[key]
            path.write_bytes(path.read_bytes().replace(b"summary-v2-test", b"private"))
        self.assertIn("record does not match", self.verify(1))

    def test_reject_any_unrelated_edits_or_changes_to_proposal(self):
        changes = [("acme", "private"), ("notes", "private"), ("live", "private"),
                   ("documents", "private"), ("guide-maintainer", "private"), ("public", "restricted"),
                   ("= 30\n", "= 31\n"), ("= 12000", "= 12"), ("fixture", "private"),
                   ("summary.v2", "private"), ("summary-v2-test", "private"), ("draft-test", "private")]
        for old, new in changes:
            with self.subTest(old=old):
                updated = COMBINED.replace(old, new)
                self.assertNotEqual(updated, COMBINED)
                self.paths["combined"].write_bytes(updated.encode())
                with self.assertRaisesRegex(Invalid, "preserve"):
                    review.record(*self.paths.values())
        for wrong in (LATEST, CANDIDATE, COMBINED + "\n" + CANDIDATE.replace("guide", "private")):
            self.paths["combined"].write_bytes(wrong.encode())
            self.assertIn("preserve", self.cli("record", *self.args, status=1))

    def test_candidate_count_collision_and_budget(self):
        for text, reason in ((LATEST, "exactly one"), (CANDIDATE.replace("guide", "notes"), "already exists"),
                             (CANDIDATE.replace("12000", str(1 << 53)), "budgets")):
            self.paths["candidate"].write_bytes(text.encode())
            self.assertIn(reason, self.cli("record", *self.args, status=1))

    def test_bad_registries_and_unreadable_inputs_are_private(self):
        for role, path in self.paths.items():
            with self.subTest(role=role):
                original = path.read_bytes()
                for bad in (b"\xff", b"[[private", b"private = 2\n" + original, original + b"\n" + original):
                    path.write_bytes(bad)
                    self.assertIn(role, self.cli("record", *self.args, status=1))
                path.unlink()
                self.assertIn("cannot read " + role, self.cli("record", *self.args, status=1))
                path.write_bytes(original)
        self.assertIn("cannot read record", self.verify(1))

    def test_swapping_latest_and_candidate_invalidates_a_record(self):
        single = LATEST.split("[[application]]")[1]
        self.paths["latest"].write_bytes(("[[application]]" + single).encode())
        self.paths["combined"].write_bytes(("[[application]]" + single + CANDIDATE).encode())
        self.saved.write_text(self.cli("record", *self.args), encoding="utf-8")
        self.args[1], self.args[3] = self.args[3], self.args[1]
        self.assertIn("record does not match", self.verify(1))

    def test_bad_records_fail_closed(self):
        raw = self.cli("record", *self.args).encode()
        for bad in (b"", b"\xffprivate", b"{}", raw + b"\n", raw + raw, raw.replace(b'"version": 1', b'"version": 2')):
            self.saved.write_bytes(bad)
            self.assertIn("record does not match", self.verify(1))

    def test_private_cli_diagnostics(self):
        for flag in ("--latest", "--candidate", "--combined", "--record"):
            error = self.cli("verify", *self.args, "--record", self.saved, flag, "private", status=1)
            self.assertIn(flag + " exactly once", error)
        for args in (["--latest", "private"], [*self.args, "--record", "private"],
                     [*self.args, "--cand", "private"], [*self.args, "private"]):
            self.assertIn("registry review", self.cli("record", *args, status=2))
        self.assertIn("registry review", self.cli("verify", *self.args, "--record=private", "private", status=2))
        self.assertIn("registry review", self.cli("verify", *self.args, status=2))
