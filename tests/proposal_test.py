"""Compose one application from separate team and operator examples."""
import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from platformctl import proposal
from platformctl.common import Invalid
from support import ROOT, git, run


CONFIG = Path(ROOT, "config")
REQUEST = (CONFIG / "request.example.toml").read_text(encoding="utf-8")
ROUTES = (CONFIG / "routes.example.toml").read_text(encoding="utf-8")


class ProposalTest(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="model request ")))
        self.request = folder / "request file.toml"
        self.routes = folder / "routes file.toml"
        self.candidate = folder / "candidate.toml"
        self.write()

    def write(self, request=REQUEST, routes=ROUTES):
        self.request.write_text(request, encoding="utf-8")
        self.routes.write_text(routes, encoding="utf-8")

    def cli(self, *args, status=0):
        result = run([sys.executable, "-EB", "-m", "platformctl", "registry", *args], cwd=ROOT)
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

    def compose(self, status=0):
        return self.cli("propose", self.request, "--routes", self.routes, status=status)

    def test_examples_round_trip_and_combined_registry(self):
        before = {p: p.read_bytes() for p in (self.request, self.routes)}
        text = self.compose()
        self.assertEqual(text, self.compose())
        self.assertEqual({p: p.read_bytes() for p in self.request.parent.iterdir()}, before)
        self.candidate.write_text(text, encoding="utf-8")
        (row,) = tomllib.loads(text)["application"]
        request = tomllib.loads(REQUEST)
        aliases = sorted(request.pop("requested_aliases"))
        self.assertEqual(row, dict(request, allowed_aliases=aliases, routes=tomllib.loads(ROUTES)["routes"]))
        self.assertEqual(json.loads(self.cli("list", self.candidate)), [dict(request, allowed_aliases=aliases)])
        for alias, deployment in (("summary", "summary-test"), ("summary.v2", "summary-v2-test")):
            reply = self.cli("resolve", self.candidate, "--company", "acme", "--application", "guide",
                             "--environment", "test", "--alias", alias)
            self.assertEqual(json.loads(reply), dict(request, alias=alias, provider="fixture", deployment=deployment))
        active = (CONFIG / "registry.example.toml").read_text(encoding="utf-8")
        self.candidate.write_text(active + "\n" + text, encoding="utf-8")
        self.assertEqual(len(json.loads(self.cli("list", self.candidate))), 3)
        self.candidate.write_text(active + "\n" + text + "\n" + text, encoding="utf-8")
        self.assertIn("duplicate company", self.cli("list", self.candidate, status=1))

    def test_case_distinct_and_dotted_aliases_are_ordered_and_quoted(self):
        request = REQUEST.replace('"summary.v2"', '"Summary"')
        routes = ROUTES.replace('"summary.v2"', '"Summary"')
        self.write(request, routes)
        text = self.compose()
        self.candidate.write_text(text, encoding="utf-8")
        inventory = json.loads(self.cli("list", self.candidate))
        self.assertEqual(inventory[0]["allowed_aliases"], ["Summary", "summary"])
        for alias, deployment in (("summary", "summary-test"), ("Summary", "summary-v2-test")):
            reply = self.cli("resolve", self.candidate, "--company", "acme", "--application", "guide",
                             "--environment", "test", "--alias", alias)
            self.assertEqual(json.loads(reply)["deployment"], deployment)
        self.assertIn('[application.routes."Summary"]', text)
        self.assertIn('[application.routes."summary"]', text)
        self.assertEqual(tomllib.loads(text)["application"][0]["allowed_aliases"], ["Summary", "summary"])
        self.write(request.replace('"Summary", "summary"', '"summary", "Summary"'), routes)
        self.assertEqual(text, self.compose())

    def test_each_scope_field_must_match(self):
        for field, value in (("company", "acme"), ("application", "guide"), ("environment", "test")):
            self.write(routes=ROUTES.replace(f'{field} = "{value}"', f'{field} = "private"'))
            self.assertIn(f"{field} must match", self.compose(status=1))
        self.write(REQUEST.replace('"acme"', '"unknown"'), ROUTES.replace('"acme"', '"unknown"'))
        self.assertIn("scope", self.compose(status=1))

    def test_role_boundaries_and_errors_do_not_echo_keys_or_values(self):
        cases = ((REQUEST + '\n[routes]\n', ROUTES),
                 (REQUEST, 'team = "private"\n' + ROUTES),
                 (REQUEST.replace("technical_owner", "private"), ROUTES),
                 (REQUEST, ROUTES.replace("provider", "private")),
                 (REQUEST, ROUTES.replace("deployment", "private")),
                 (REQUEST, ROUTES + '\n[routes.private]\nprovider = "fixture"\ndeployment = "test"\n'),
                 (REQUEST.replace("summary.v2", "private"), ROUTES))
        for request, routes in cases:
            self.write(request, routes)
            self.assertIn("proposal:", self.compose(status=1))

    def test_empty_incomplete_and_invalid_inputs_preserve_both_files(self):
        for request, routes, error in (
                ("", ROUTES, "request file"), (REQUEST, "", "routes file"),
                (REQUEST.replace('team = "documents"', ''), ROUTES, "request file"),
                (REQUEST, ROUTES.replace('company = "acme"', ''), "routes file"),
                (REQUEST, ROUTES.split('[routes."summary.v2"]')[0], "alias routes"),
                (REQUEST, ROUTES.replace('provider = "fixture"', '', 1), "alias routes"),
                (REQUEST, ROUTES.replace('deployment = "summary-test"', ''), "alias routes"),
                (REQUEST.replace("= 30", "= true"), ROUTES, "budgets"),
                (REQUEST.replace("= 12000", "= 9007199254740992"), ROUTES, "budgets"),
                (REQUEST.replace('"public"', '"private"'), ROUTES, "classification")):
            self.write(request, routes)
            before = self.request.read_bytes(), self.routes.read_bytes()
            self.assertIn(error, self.compose(status=1))
            self.assertEqual((self.request.read_bytes(), self.routes.read_bytes()), before)

    def test_unreadable_directory_and_unexpected_arguments(self):
        for request, routes in ((self.request.parent, self.routes), (self.request, self.routes.parent)):
            self.assertIn("cannot read", self.cli("propose", request, "--routes", routes, status=1))
        self.assertIn("unexpected", self.cli("propose", self.request, "--routes", self.routes,
                                             "private", status=2))

    def test_parser_errors_are_private_for_proposals_only(self):
        before = {p: p.read_bytes() for p in (self.request, self.routes)}
        self.assertIn("registry propose", self.cli("propose", self.request, "--routes", self.routes,
                                                   "--help=private", status=2))
        self.assertEqual({p: p.read_bytes() for p in self.request.parent.iterdir()}, before)
        self.assertIn("ordinary-marker", self.cli("list", self.request, "ordinary-marker", status=2))

    def test_invalid_budgets_aliases_and_metadata(self):
        for field, default in (("requests_per_minute", "30"), ("tokens_per_minute", "12000")):
            for value in ("true", "0", "-1", "3.5", '"30"', str(1 << 53)):
                self.write(REQUEST.replace(f"{field} = {default}", f"{field} = {value}"))
                with self.assertRaisesRegex(Invalid, "budget"):
                    proposal.propose(self.request, self.routes)
            self.write(REQUEST.replace(f"{field} = {default}", f"{field} = {(1 << 53) - 1}"))
            self.assertEqual(tomllib.loads(proposal.propose(self.request, self.routes))["application"][0][field],
                             (1 << 53) - 1)
        for old, new in (('"public"', '"other"'), ('"documents"', '""'), ('"guide-maintainer"', 'true'),
                         ('["summary.v2", "summary"]', "[]"), ('"summary.v2"', '"summary"'),
                         ('"summary.v2"', '"SUMMARY.V2"'), ('"summary.v2"', '"bad label"')):
            self.write(REQUEST.replace(old, new))
            with self.assertRaisesRegex(Invalid, "ownership, scope, classification, budgets and exact alias routes"):
                proposal.propose(self.request, self.routes)

    def test_missing_duplicate_unreadable_and_invalid_inputs(self):
        self.assertIn("required", self.cli("propose", self.request, status=2))
        self.assertIn("required", self.cli("propose", self.request, "--rou", self.routes, status=2))
        self.assertIn("exactly once", self.cli("propose", self.request, "--routes", self.routes,
                                               "--routes", self.routes, status=1))
        for path in (self.request, self.routes):
            self.write()
            path.unlink()
            self.assertIn("cannot read", self.compose(status=1))
            for invalid in (b"\xff", b"private = [", b"private = 1\nprivate = 2"):
                path.write_bytes(invalid)
                self.assertIn("valid UTF-8 TOML", self.compose(status=1))

    def test_reparse_checks_the_emitted_registration(self):
        original = proposal.json.dumps

        def changed(value):
            if value == "summary-test":
                return '"different"'
            return original(value)

        with patch.object(proposal.json, "dumps", changed), self.assertRaisesRegex(Invalid, "does not match"):
            proposal.propose(self.request, self.routes)
        with patch.object(proposal.json, "dumps", return_value="["), self.assertRaisesRegex(Invalid, "cannot validate"):
            proposal.propose(self.request, self.routes)

    def test_private_examples_remain_ignored(self):
        for name in ("request", "routes", "candidate"):
            path = f"config/{name}.local.toml"
            self.assertEqual(git(ROOT, "check-ignore", "--no-index", path), path)
