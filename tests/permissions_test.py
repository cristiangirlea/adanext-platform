import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

from platformctl import permissions
from platformctl.common import Invalid, load_toml
from support import ROOT, run


POLICY = Path(ROOT, "config", "permissions.example.toml")
DIRECTORY = Path(ROOT, "tests", "fixtures", "permissions", "directory.toml")
OPERATOR = ("acme", "operator", "inventory")


class GroupRulesTest(unittest.TestCase):
    def setUp(self):
        self.rules = load_toml(POLICY)
        self.directory = load_toml(DIRECTORY)
        self.member = self.directory["member"][0]
        self.policy = permissions.Policy(self.rules, lambda: self.directory)

    def test_inheritance_and_exact_server_tool_and_company(self):
        self.assertEqual(self.policy.tools(*OPERATOR), ["list_regions", "service_health"])
        self.assertTrue(self.policy.allows(*OPERATOR, "service_health"))
        self.assertFalse(self.policy.allows(*OPERATOR, "service"))
        self.assertEqual(self.policy.tools("acme", "operator", "another"), [])
        self.assertEqual(self.policy.tools("other", "operator", "inventory"), [])
        self.assertEqual(self.policy.tools("acme", "absent", "inventory"), [])
        for path, allowed in (("/acme/operations", True), ("/acme/operations-west", False),
                              ("/acme/operations/eu/west", True), ("/acme", False)):
            with self.subTest(path=path):
                self.member["groups"] = [path]
                self.assertEqual(self.policy.allows(*OPERATOR, "service_health"), allowed)

    def test_deny_wins_across_groups_and_rule_order(self):
        visitor = ("acme", "visitor", "inventory")
        for _ in range(2):
            policy = permissions.Policy(self.rules, lambda: self.directory)
            for _ in range(2):
                self.assertEqual(policy.tools(*visitor), ["list_regions"])
                self.assertFalse(policy.allows(*visitor, "service_health"))
                self.directory["member"][1]["groups"].reverse()
            self.rules["rule"].reverse()

    def test_only_the_second_group_grants_access(self):
        self.member["groups"] = ["/acme/finance", "/acme/operations/emea"]
        self.assertIn("service_health", self.policy.tools(*OPERATOR))
        self.assertTrue(self.policy.allows(*OPERATOR, "service_health"))

    def test_replacing_the_directory_after_discovery(self):
        self.assertIn("service_health", self.policy.tools(*OPERATOR))
        self.directory = load_toml(DIRECTORY)
        self.directory["member"][0]["groups"] = ["/acme/finance"]
        self.assertFalse(self.policy.allows(*OPERATOR, "service_health"))
        self.assertNotIn("service_health", self.policy.tools(*OPERATOR))
        self.directory = load_toml(DIRECTORY)
        self.assertTrue(self.policy.allows(*OPERATOR, "service_health"))
        self.assertIn("service_health", self.policy.tools(*OPERATOR))

    def test_membership_is_read_again_after_discovery(self):
        self.assertIn("service_health", self.policy.tools(*OPERATOR))
        self.member["groups"] = []
        self.assertFalse(self.policy.allows(*OPERATOR, "service_health"))
        self.assertEqual(self.policy.tools(*OPERATOR), [])
        self.member["groups"] = ["/acme/operations"]
        self.assertTrue(self.policy.allows(*OPERATOR, "service_health"))
        self.member["active"] = False
        self.assertFalse(self.policy.allows(*OPERATOR, "service_health"))
        self.member["active"] = True
        self.directory["suspended_companies"] = ["acme"]
        self.assertEqual(self.policy.tools(*OPERATOR), [])
        self.assertFalse(self.policy.allows(*OPERATOR, "service_health"))

    def test_no_rules_and_no_directory(self):
        empty = permissions.Policy({"rule": []}, lambda: self.directory)
        self.assertFalse(empty.allows(*OPERATOR, "service_health"))
        self.assertEqual(empty.tools(*OPERATOR), [])
        self.directory = None
        with self.assertRaises(Invalid):
            self.policy.allows(*OPERATOR, "service_health")

    def test_inconsistent_directory_never_returns_a_partial_grant(self):
        for update in ({"groups": [" /acme"]}, {"groups": ["/acme/operations", "/other/operations"]},
                       {"groups": "/acme/operations"}, {"active": "false"}, {"active": 1},
                       {"company": "unknown"}, {"subject": ""}, {"extra": True}):
            with self.subTest(update=update):
                self.directory = load_toml(DIRECTORY)
                self.directory["member"][0].update(update)
                with self.assertRaises(Invalid):
                    self.policy.tools(*OPERATOR)
        self.directory = load_toml(DIRECTORY)
        self.directory["member"].append(copy.deepcopy(self.member))
        with self.assertRaisesRegex(Invalid, "duplicate"):
            self.policy.allows(*OPERATOR, "service_health")

    def test_duplicate_grants_and_same_names_in_two_companies(self):
        self.rules["rule"].append(dict(self.rules["rule"][0]))
        self.rules["rule"].append(dict(self.rules["rule"][0], group="/other/operations", tool="status"))
        policy = permissions.Policy(self.rules, lambda: self.directory)
        self.assertEqual(policy.tools(*OPERATOR), ["list_regions", "service_health"])
        self.assertEqual(policy.tools("other", "operator", "inventory"), ["status"])

    def test_deny_on_an_ancestor_overrides_a_team_allow(self):
        self.rules["rule"].append(dict(self.rules["rule"][0], group="/acme", effect="deny"))
        policy = permissions.Policy(self.rules, lambda: self.directory)
        self.assertFalse(policy.allows(*OPERATOR, "service_health"))

    def test_bad_directory_and_requested_names(self):
        for snapshot in ({"member": []}, {"member": [], "suspended_companies": "acme"},
                         {"member": [], "suspended_companies": ["unknown"]}):
            self.directory = snapshot
            with self.assertRaises(Invalid):
                self.policy.tools(*OPERATOR)
        self.directory = load_toml(DIRECTORY)
        for args in (("unknown", "operator", "inventory"), ("acme", "", "inventory"),
                     ("acme", "operator", "*")):
            with self.assertRaises(Invalid):
                self.policy.tools(*args)
        with self.assertRaises(Invalid):
            self.policy.allows(*OPERATOR, "")

    def test_invalid_rules_stop_the_entire_policy(self):
        for change in ({"group": ""}, {"group": "acme"}, {"group": "/unknown/team"},
                       {"group": "/acme//team"}, {"group": "/acme/.."}, {"group": "/acme/"},
                       {"tool": "*"}, {"server": ""}, {"effect": "grant"}, {"typo": 1}):
            with self.subTest(change=change):
                rules = copy.deepcopy(self.rules)
                rules["rule"][1].update(change)
                with self.assertRaises(Invalid):
                    permissions.Policy(rules, lambda: self.directory)


class PermissionsCommandTest(unittest.TestCase):
    def command(self, *args, directory=DIRECTORY, policy=POLICY):
        return run([sys.executable, "-m", "platformctl", "permissions", str(policy),
                    "--directory", str(directory), "--company", "acme", "--subject", "operator",
                    "--server", "inventory", *args], ROOT)

    def test_help_names_both_modes_and_the_denial_status(self):
        result = run([sys.executable, "-m", "platformctl", "permissions", "--help"], ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        help_text = " ".join(result.stdout.split())
        for part in ("--list", "--tool", "exit 3 if denied"):
            self.assertIn(part, help_text)

    def test_examples(self):
        listed = self.command("--list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout), ["list_regions", "service_health"])
        allowed = self.command("--tool", "service_health")
        self.assertEqual((allowed.returncode, allowed.stdout, allowed.stderr), (0, "allow\n", ""))
        denied = self.command("--tool", "unlisted")
        self.assertEqual((denied.returncode, denied.stdout, denied.stderr), (3, "deny\n", ""))

    def test_bad_input_prints_one_error_and_no_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp, "bad.toml")
            for data in (b"rule = [", b"rule = 1", b"rule = [{}]", b"\xff"):
                bad.write_bytes(data)
                result = self.command("--list", policy=bad)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertEqual(len(result.stderr.splitlines()), 1)
            for path in (bad, Path(tmp, "missing"), Path(tmp)):
                result = self.command("--tool", "service_health", directory=path)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertEqual(len(result.stderr.splitlines()), 1)
