import contextlib
import io
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from modules.gateway.admin import directory_policy as directory
from platformctl.common import Invalid


SUBJECT = "12345678-1234-1234-1234-123456789012"
ALLOW = {"group": "/acme/sales", "server": "inventory", "tool": "health", "effect": "allow"}
RULES = {"rule": [ALLOW, dict(ALLOW, group="/acme/sales/visitors", effect="deny"),
                  dict(ALLOW, server="another", tool="other")]}
ROSTER = {"subjects": [SUBJECT], "suspended_companies": []}


class Keycloak:
    def __init__(self):
        self.user = {"id": SUBJECT, "enabled": True, "attributes": {"company": ["acme"]}}
        self.groups = [{"id": "g1", "path": "/acme/sales/emea"}]
        self.count = {"count": 1}
        self.reads = []

    def __call__(self, args):
        verb, resource, *flags = args
        if verb != "get":
            raise AssertionError("only reads are allowed")
        if resource == f"users/{SUBJECT}" and flags != ["--fields", "id,enabled,attributes(company)"]:
            raise AssertionError("kcadm needs an explicit nested company projection")
        self.reads.append(resource)
        if resource == f"users/{SUBJECT}/groups":
            query = flags[flags.index("-q") + 1]
            limit = int(query.removeprefix("max="))
            return json.dumps(self.groups[:limit])
        data = {f"users/{SUBJECT}": self.user, f"users/{SUBJECT}/groups/count": self.count}
        return json.dumps(data[resource])


class DirectoryTest(unittest.TestCase):
    def setUp(self):
        self.kc = Keycloak()

    def render(self, roster=ROSTER, rules=RULES, backend="inventory", ttl=60, clock=lambda: 100):
        return json.loads(directory.render(self.kc, rules, roster, backend, ttl, clock))

    def matches(self, **kwargs):
        return self.render(**kwargs)["spec"]["backend"]["mcp"]["authorization"]["policy"]["matchExpressions"]

    def test_scoped_expiring_policy(self):
        obj = self.render()
        self.assertEqual(self.kc.reads, [f"users/{SUBJECT}", f"users/{SUBJECT}/groups",
                                        f"users/{SUBJECT}/groups/count"])
        self.assertEqual(obj["metadata"], {"name": "directory-inventory", "namespace": "agentgateway-system"})
        self.assertEqual(obj["spec"]["targetRefs"], [
            {"group": "agentgateway.dev", "kind": "AgentgatewayBackend", "name": "inventory"}])
        auth = obj["spec"]["backend"]["mcp"]["authorization"]
        self.assertEqual(auth["action"], "Require")
        match, = auth["policy"]["matchExpressions"]
        self.assertIn('jwt.company == "acme"', match)
        self.assertIn(f'jwt.sub == "{SUBJECT}"', match)
        self.assertIn('request.startTime < timestamp("1970-01-01T00:02:40Z")', match)
        self.assertIn('mcp.tool.name in ["health"]', match)
        self.assertNotIn("other", match)
        self.assertNotIn("groups", match)
        self.assertNotIn("/acme", json.dumps(obj))

    def test_alternative_subjects_share_one_required_expression(self):
        second = SUBJECT[:-1] + "3"
        other = Keycloak()
        other.user["id"] = second

        first = self.kc

        def combined(args):
            if second in args[1]:
                return other([args[0], args[1].replace(second, SUBJECT), *args[2:]])
            return first(args)

        self.kc = combined
        expression, = self.matches(roster=dict(ROSTER, subjects=[SUBJECT, second]))
        self.assertIn(SUBJECT, expression)
        self.assertIn(second, expression)
        self.assertEqual(expression.count(" || "), 1)

    def test_withdrawal_restoration_and_explicit_deny(self):
        self.assertNotEqual(self.matches(), ["false"])
        self.kc.groups, self.kc.count = [], {"count": 0}
        self.assertEqual(self.matches(), ["false"])
        self.kc.groups, self.kc.count = [{"id": "a", "path": "/acme/sales"}], {"count": 1}
        self.assertNotEqual(self.matches(), ["false"])
        self.kc.groups.append({"id": "b", "path": "/acme/sales/visitors"})
        self.kc.count = {"count": 2}
        self.assertEqual(self.matches(), ["false"])

    def test_no_grants_and_suspension(self):
        self.assertEqual(self.matches(roster=dict(ROSTER, subjects=[])), ["false"])
        self.assertEqual(self.matches(backend="unlisted"), ["false"])
        self.assertEqual(self.matches(roster=dict(ROSTER, suspended_companies=["acme"])), ["false"])
        self.kc.user["enabled"] = False
        self.assertEqual(self.matches(), ["false"])
        self.assertEqual(self.kc.reads[-1], f"users/{SUBJECT}")

    def test_only_complete_directory_data(self):
        for groups, count in (([], 1), ([{"id": "one"}], 1), ([{"id": "a", "path": "/other/sales"}], 1),
                              (self.kc.groups * 2, 2), (self.kc.groups, True),
                              (self.kc.groups * 101, 101)):
            self.kc.groups, self.kc.count = groups, {"count": count}
            with self.assertRaises(Invalid):
                self.render()
        for change in ({"enabled": 1}, {"attributes": {}}, {"attributes": {"company": ["acme", "other"]}},
                       {"id": "different"}):
            self.kc = Keycloak()
            self.kc.user.update(change)
            with self.assertRaises(Invalid):
                self.render()

    def test_scope_and_lifetime_limits(self):
        for options in ({"backend": "bad/name"}, {"ttl": 29}, {"ttl": 301},
                        {"clock": iter([100, 160]).__next__}):
            with self.assertRaises(Invalid):
                self.render(**options)
        for ids in ([SUBJECT, SUBJECT], ["not-a-uuid"], [None], [SUBJECT] * 33):
            with self.assertRaises(Invalid):
                self.render(roster=dict(ROSTER, subjects=ids))
        for seconds in (30, 300):
            self.assertNotEqual(self.matches(ttl=seconds), ["false"])

    def test_exact_byte_limit(self):
        # The tool name consists of ASCII letters, so adding a letter adds one byte.
        def render(tool):
            return directory.render(self.kc, {"rule": [dict(ALLOW, tool=tool)]},
                                    ROSTER, "inventory", 60, lambda: 100)
        size = len(render("a").encode())
        name = "a" * (100_000 - size + 1)
        self.assertEqual(len(render(name).encode()), 100_000)
        with self.assertRaisesRegex(Invalid, "too large"):
            render(name + "a")

    def test_roster_limits_before_reads(self):
        ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(33)]
        aliases = [f"tenant-{i}" for i in range(33)]
        for field, values in (("subjects", ids), ("suspended_companies", aliases)):
            with self.assertRaisesRegex(Invalid, "at most 32"):
                self.render(roster=dict(ROSTER, **{field: values}))
            self.assertEqual(self.kc.reads, [])

        requested = []

        def inactive(args):
            subject = args[1].split("/")[1]
            requested.append(subject)
            return json.dumps({"id": subject, "enabled": False})

        roster = {"subjects": ids[:32], "suspended_companies": aliases[:32]}
        self.assertEqual(directory.snapshot(inactive, roster)["member"], [])
        self.assertCountEqual(requested, ids[:32])

    def test_group_limit_with_distinct_groups(self):
        self.kc.groups = [{"id": str(i), "path": f"/acme/sales/team-{i}"} for i in range(100)]
        self.kc.count = {"count": 100}
        self.assertNotEqual(self.matches(), ["false"])
        self.kc.groups.append({"id": "extra", "path": "/acme/sales/extra"})
        self.kc.count = {"count": 101}
        with self.assertRaisesRegex(Invalid, "at most 100"):
            self.render()

    def test_late_failure_emits_no_partial_policy(self):
        second = SUBJECT[:-1] + "3"
        roster = dict(ROSTER, subjects=[SUBJECT, second])
        def read(args):
            if args[1] == f"users/{second}/groups/count":
                raise directory.companies.Failed("late failure")
            if args[1] == f"users/{second}":
                return json.dumps(dict(self.kc.user, id=second))
            return self.kc([args[0], args[1].replace(second, SUBJECT), *args[2:]])
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(directory.permissions, "read_file", side_effect=[RULES, roster]),
              patch.object(directory.companies, "kcadm", return_value=read),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            rc = directory.main(["policy", "--roster", "roster", "--backend", "inventory",
                                 "--valid-for", "60", "--context", "local", "--pod", "keycloak-0"])
        self.assertEqual((rc, out.getvalue()), (1, ""))
        self.assertIn("Keycloak read failed", err.getvalue())
        self.assertEqual(self.kc.reads[-2:], [f"users/{SUBJECT}/groups/count", f"users/{SUBJECT}/groups"])

    def test_group_paths_are_utf8_even_with_a_legacy_host_encoding(self):
        execute = subprocess.run
        raw = json.dumps([{"id": "g1", "path": "/acme/caf\u00e9"}], ensure_ascii=False).encode("utf-8")

        def kubectl(command, **options):
            # Emulate the host default only when the adapter leaves the encoding unspecified.
            if options.get("text"):
                options.setdefault("encoding", "cp1252")
            if f"users/{SUBJECT}/groups" in command:
                return execute([sys.executable, "-c", f"import sys; sys.stdout.buffer.write({raw!r})"], **options)
            args = command[command.index("get"):-4]
            output = self.kc(args)
            if not options.get("text"):
                output = output.encode("utf-8")
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr=b"")

        def render():
            return directory.render(directory.companies.kcadm("local", "keycloak-0"),
                                    {"rule": [dict(ALLOW, group="/acme/caf\u00e9")]},
                                    ROSTER, "inventory", 60, lambda: 100)

        with patch.object(directory.companies.subprocess, "run", side_effect=kubectl):
            self.assertIn("health", render())
            raw = raw.replace(b"\xc3\xa9", b"\xff")
            with self.assertRaisesRegex(Invalid, "Keycloak read failed"):
                render()

    def test_operator_command(self):
        args = ["policy", "--roster", "roster", "--backend", "inventory", "--valid-for", "60",
                "--context", "local", "--pod", "keycloak-0"]
        for error in (None, directory.companies.Failed("private diagnostic"), ValueError("private diagnostic")):
            out, err = io.StringIO(), io.StringIO()
            with (patch.object(directory.permissions, "read_file", side_effect=[RULES, ROSTER]),
                  patch.object(directory.companies, "kcadm", return_value=self.kc) as login,
                  contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
                if error:
                    login.return_value = unittest.mock.Mock(side_effect=error)
                rc = directory.main(args)
                login.assert_called_once_with("local", "keycloak-0")
            if error:
                self.assertEqual((rc, out.getvalue()), (1, ""))
                self.assertIn("Keycloak read failed", err.getvalue())
                self.assertNotIn("private diagnostic", err.getvalue())
            else:
                self.assertEqual((rc, err.getvalue()), (0, ""))
                self.assertEqual(json.loads(out.getvalue())["kind"], "AgentgatewayPolicy")
