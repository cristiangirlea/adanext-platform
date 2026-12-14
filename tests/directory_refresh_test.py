import contextlib
import copy
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from modules.gateway.admin import directory_refresh as refresh


SUBJECT = "12345678-1234-1234-1234-123456789012"
BACKEND = "inventory"
POLICY = "directory-" + BACKEND
ROSTER = f'subjects = ["{SUBJECT}"]\nsuspended_companies = []\n'
RULES = '[[rule]]\nserver = "inventory"\ntool = "health"\ngroup = "/acme/sales"\neffect = "allow"\n'


def installed():
    obj = json.loads(refresh.directory.render(None, {"rule": []},
                    {"subjects": [], "suspended_companies": []}, BACKEND, 60))
    obj["metadata"].update(uid="policy-id", generation=1, resourceVersion="10")
    obj["status"] = {"ancestors": [{"controllerName": "agentgateway.dev/agentgateway",
        "ancestorRef": {"group": "gateway.networking.k8s.io", "kind": "Gateway",
                        "name": "agentgateway-proxy", "namespace": "agentgateway-system"},
        "conditions": [
        {"type": name, "status": "True", "observedGeneration": 1} for name in ("Accepted", "Attached")]}]}
    return obj


class RefreshTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.rules = Path(work.name) / "rules.toml"
        self.roster = Path(work.name) / "roster.toml"
        self.rules.write_text(RULES, encoding="utf-8")
        self.roster.write_text(ROSTER, encoding="utf-8")
        self.args = [str(self.rules), "--roster", str(self.roster), "--backend", BACKEND,
                     "--context", "operator", "--kcadm", "reader", "--reader-config", "readonly.config",
                     "--valid-for", "60", "--every", "15", "--cycles", "1"]
        self.current = installed()
        self.groups = [{"id": "abc", "path": "/acme/sales/north"}]
        self.count = None
        self.commands = []
        self.patches = []
        self.paths = []
        self.failure = None
        self.reply = None
        self.monotonic = lambda: 100

    def execute(self, cmd, **kwargs):
        self.commands.append(cmd)
        self.assertEqual(kwargs, {"stdin": subprocess.DEVNULL, "capture_output": True,
                                  "timeout": 30, "check": True})
        if cmd[0] == "reader":
            self.assertEqual(cmd[1], "get")
            self.assertEqual(cmd[-4:], ["-r", "mcp", "--config", "readonly.config"])
            if self.failure == "read":
                raise subprocess.TimeoutExpired(cmd, 30, stderr=b"private")
            data = {f"users/{SUBJECT}": {"id": SUBJECT, "enabled": True, "attributes": {"company": ["acme"]}},
                    f"users/{SUBJECT}/groups": self.groups,
                    f"users/{SUBJECT}/groups/count": {"count": len(self.groups) if self.count is None else self.count}}
            obj = data[cmd[2]]
        else:
            self.assertEqual(cmd[:5], ["kubectl", "--context", "operator", "-n", "agentgateway-system"])
            self.assertEqual(cmd[6:10], ["agentgatewaypolicies.agentgateway.dev", POLICY, "-o", "json"])
            self.assertNotIn(SUBJECT, str(cmd))
            if cmd[5] == "get":
                if self.failure == "missing":
                    raise FileNotFoundError("private")
                obj = self.current
            else:
                self.assertEqual(cmd[5], "patch")
                self.assertEqual(cmd[10:12], ["--type=json", "--patch-file"])
                path = Path(cmd[12])
                self.paths.append(path)
                ops = json.loads(path.read_text(encoding="utf-8"))
                self.patches.append(ops)
                meta = self.current["metadata"]
                self.assertEqual(ops[:2], [
                    {"op": "test", "path": "/metadata/uid", "value": "policy-id"},
                    {"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]}])
                self.assertEqual(len(ops), 3)
                self.assertEqual(ops[2]["op"], "replace")
                self.assertEqual(ops[2]["path"], "/spec/backend/mcp/authorization/policy/matchExpressions")
                if self.failure == "conflict":
                    raise subprocess.CalledProcessError(1, cmd, stderr=b"private")
                self.current["spec"]["backend"]["mcp"]["authorization"]["policy"]["matchExpressions"] = ops[2]["value"]
                if self.reply is not None:
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(self.reply).encode(), stderr=b"")
                meta["resourceVersion"] = str(int(meta["resourceVersion"]) + 1)
                meta["generation"] += 1
                for c in self.current["status"]["ancestors"][0]["conditions"]:
                    c["observedGeneration"] = meta["generation"]
                obj = self.current
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(obj).encode(), stderr=b"")

    def invoke(self, expected, *extra, after=None, diagnostic=None):
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              patch.object(refresh.subprocess, "run", side_effect=self.execute),
              patch.object(refresh.time, "sleep", side_effect=after) as sleep,
              patch.object(refresh.time, "monotonic", side_effect=self.monotonic)):
            code = refresh.main(self.args + list(extra))
        self.assertEqual(code, expected, err.getvalue())
        for path in self.paths:
            self.assertFalse(path.exists())
        self.assertNotIn(SUBJECT, out.getvalue() + err.getvalue())
        self.assertNotIn("private", out.getvalue() + err.getvalue())
        if expected:
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(len(err.getvalue().splitlines()), 1)
            if diagnostic:
                self.assertIn(diagnostic, err.getvalue())
        else:
            self.assertIn("Submitted", out.getvalue())
            self.assertEqual(err.getvalue(), "")
        return sleep

    def test_change_membership_rules_and_roster(self):
        def change(seconds):
            self.assertEqual(seconds, 15)
            if len(self.patches) == 1:
                self.groups = []
            elif len(self.patches) == 2:
                self.groups = [{"id": "abc", "path": "/acme/sales"}]
                self.rules.write_text(RULES.replace("health", "list"), encoding="utf-8")
            else:
                self.roster.write_text(ROSTER.replace("[]", '["acme"]'), encoding="utf-8")

        sleep = self.invoke(0, "--cycles", "4", after=change)
        self.assertEqual(sleep.call_count, 3)
        first, second, third, fourth = [ops[2]["value"] for ops in self.patches]
        self.assertIn('"health"', first[0])
        self.assertEqual(second, ["false"])
        self.assertIn('"list"', third[0])
        self.assertEqual(fourth, ["false"])

    def test_no_extension_after_incomplete_snapshot(self):
        def incomplete(_):
            self.count = 2
        self.invoke(1, "--cycles", "3", after=incomplete)
        self.assertEqual(len(self.patches), 1)

    def test_failure_stops_without_retry(self):
        for failure in ("missing", "read", "conflict"):
            with self.subTest(failure=failure):
                self.failure = failure
                self.invoke(1, "--cycles", "2").assert_not_called()
                self.assertEqual(len(self.patches), int(failure == "conflict"))

    def test_wrong_or_detached_policy_stops_before_read(self):
        original = installed()
        for change in (
                lambda p: p["spec"].update(targetRefs=[]),
                lambda p: p["spec"]["targetRefs"][0].update(name="other"),
                lambda p: p["metadata"].update(deletionTimestamp="pending"),
                lambda p: p["metadata"].update(namespace="other"),
                lambda p: p["spec"]["backend"]["mcp"]["authorization"].update(action="Allow"),
                lambda p: p["status"].update(ancestors=[]),
                lambda p: p["status"]["ancestors"][0].pop("ancestorRef"),
                lambda p: p["status"]["ancestors"][0].pop("controllerName"),
                lambda p: p["status"]["ancestors"][0].update(controllerName="example.invalid/another"),
                lambda p: p["status"]["ancestors"][0]["ancestorRef"].update(name="other"),
                lambda p: p["status"]["ancestors"][0]["ancestorRef"].update(namespace="other"),
                lambda p: p["status"]["ancestors"][0]["conditions"][0].update(status="False"),
                lambda p: p["status"]["ancestors"][0]["conditions"][1].update(observedGeneration=0),
                lambda p: p["status"]["ancestors"][0]["conditions"][0].pop("observedGeneration"),
                lambda p: p["spec"].update(targetSelectors=[{}]),
                lambda p: p.pop("metadata")):
            self.current = copy.deepcopy(original)
            change(self.current)
            self.commands.clear()
            self.invoke(1)
            self.assertEqual(len(self.commands), 1)
        self.assertFalse(self.patches)

    def test_replacement_between_cycles_stops_before_second_update(self):
        def replace(_):
            self.current["metadata"]["uid"] = "replacement"
        self.invoke(1, "--cycles", "2", after=replace)
        self.assertEqual(len(self.patches), 1)

    def test_incomplete_or_different_patch_response(self):
        for answer in ({}, installed()):
            self.reply = answer
            self.invoke(1, "--cycles", "2").assert_not_called()

    def test_bad_input_keeps_diagnostics_private(self):
        self.roster.write_text(ROSTER + "private = 123\n", encoding="utf-8")
        self.invoke(1)
        self.assertEqual(len(self.commands), 1)
        self.assertFalse(self.patches)

    def test_spec_changed_between_updates(self):
        def alter(_):
            self.current["metadata"]["generation"] += 1
            for c in self.current["status"]["ancestors"][0]["conditions"]:
                c["observedGeneration"] += 1
        self.invoke(1, "--cycles", "2", after=alter)
        self.assertEqual(len(self.patches), 1)

    def test_expired_during_patch_stops_before_another_cycle(self):
        def slow_patch(cmd, **kwargs):
            result = execute(cmd, **kwargs)
            if cmd[0] == "kubectl" and cmd[5] == "patch":
                clock.return_value += 61
            return result
        execute = self.execute
        with patch.object(refresh.time, "time", return_value=100) as clock:
            with patch.object(self, "execute", side_effect=slow_patch):
                self.invoke(1, "--cycles", "2", diagnostic="patch may have applied").assert_not_called()
        self.assertEqual(len(self.patches), 1)

    def test_unchanged_grants_get_a_new_deadline(self):
        with patch.object(refresh.time, "time", return_value=100) as clock:
            def advance(seconds):
                clock.return_value += seconds
            self.invoke(0, "--cycles", "2", after=advance)
        self.assertEqual(len(self.patches), 2)
        for ops, deadline in zip(self.patches, ("00:02:40Z", "00:02:55Z")):
            expression, = ops[2]["value"]
            self.assertIn(SUBJECT, expression)
            self.assertIn('"health"', expression)
            self.assertIn("1970-01-01T" + deadline, expression)

    def delayed_input(self, seconds, expected):
        read = refresh.permissions.read_file
        with patch.object(refresh.time, "time", return_value=100) as clock:
            def delayed(path):
                data = read(path)
                if Path(path) == self.rules:
                    clock.return_value += seconds
                return data
            with patch.object(refresh.permissions, "read_file", side_effect=delayed):
                self.invoke(expected)

    def test_expired_while_reading_inputs(self):
        self.delayed_input(61, 1)
        self.assertFalse(self.patches)

    def test_deadline_includes_file_reads(self):
        self.delayed_input(7, 0)
        self.assertIn("1970-01-01T00:02:40Z", self.patches[0][2]["value"][0])

    def test_unchanged_deny_all_needs_no_directory_read(self):
        self.roster.write_text("subjects = []\nsuspended_companies = []\n", encoding="utf-8")
        self.reply = installed()
        self.invoke(0, "--cycles", "2")
        self.assertEqual(len(self.patches), 2)
        for ops in self.patches:
            self.assertEqual(ops[2]["value"], ["false"])
            self.assertEqual(ops[1]["value"], "10")
        self.assertTrue(all(cmd[0] == "kubectl" for cmd in self.commands))

    def test_sleep_counts_work_time_and_never_goes_negative(self):
        for elapsed, remaining in ((7, 8), (17, 0)):
            with self.subTest(elapsed=elapsed):
                self.monotonic = iter([100, 100 + elapsed, 100 + max(15, elapsed)]).__next__
                sleep = self.invoke(0, "--cycles", "2")
                sleep.assert_called_once_with(remaining)

    def test_expired_before_patch(self):
        with patch.object(refresh.time, "time", side_effect=[100, 100, 100, 161]):
            self.invoke(1)
        self.assertFalse(self.patches)

    def test_invalid_inputs_before_commands(self):
        for option, value in (("--backend", "wrong/name"), ("--cycles", "0"), ("--cycles", "101"),
                              ("--valid-for", "29"), ("--valid-for", "301"), ("--every", "4"),
                              ("--every", "31"), ("--context", " "), ("--reader-config", "")):
            self.invoke(1, option, value)
        self.assertFalse(self.commands)
