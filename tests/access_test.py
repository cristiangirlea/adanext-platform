"""The access module's service (modules/access/base/access.py): its decisions equal platformctl's
own evaluator, and every doubtful state refuses. No network but loopback."""
import contextlib
from contextlib import closing
import importlib.util
import io
import json
import os
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from platformctl.permissions import Policy  # noqa: E402

PROGRAM = ROOT / "modules" / "access" / "base" / "access.py"
_SPEC = importlib.util.spec_from_file_location("access_service", PROGRAM)
access = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(access)

RULES = """
[[rule]]
server = "inventory"
tool = "lookup"
group = "/acme/sales"
effect = "allow"
"""
NOBODY = "companies = []\n"


class FakeRealm(BaseHTTPRequestHandler):
    """Enough of the identity server's API: a token, users, groups, children and members."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, value, status=200):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        good = form == {"grant_type": ["client_credentials"], "client_id": ["reader"], "client_secret": ["s3cret"]}
        self.answer({"access_token": "t"} if good else {"error": "no"}, 200 if good else 401)

    def do_GET(self):
        world = self.server.world
        url = urlsplit(self.path)
        world.paths.append(self.path)
        if self.headers.get("Authorization") != "Bearer t":
            return self.answer({}, 401)
        path = url.path.removeprefix("/admin/realms/mcp/")
        if path in world.moves:
            # Someone else's change, just before this list is read.
            world.moves.pop(path)()
        if path in world.override:
            return self.answer(*world.override[path])
        limit = int(parse_qs(url.query)["max"][0])
        parts = path.split("/")
        if path == "users":
            found = world.users
        elif path == "groups":
            found = [g for g in world.groups if g["path"].count("/") == 1]
        elif parts[2] == "children":
            parent = next(g["path"] for g in world.groups if g["id"] == parts[1])
            found = [g for g in world.groups if g["path"].rpartition("/")[0] == parent]
        elif parts[0] == "users":
            found = [g for g in world.groups if parts[1] in world.joined[g["id"]]]
        else:
            found = [{"id": u} for u in world.joined.get(parts[1], [])]
        self.answer(found[:limit])


class World:
    def __init__(self):
        self.users, self.groups, self.joined, self.override, self.moves, self.paths = [], [], {}, {}, {}, []

    def user(self, uid, company="acme", enabled=True, **extra):
        self.users.append({"id": uid, "enabled": enabled,
                           "attributes": {"company": [company]} if company else {}} | extra)
        return self

    def group(self, path, *members):
        gid = f"g{len(self.groups)}"
        self.groups.append({"id": gid, "path": path, "subGroupCount": 1})
        self.joined[gid] = list(members)
        return self


class DirectoryTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.write(RULES, NOBODY)
        (self.folder / "secret").write_text("s3cret\n", encoding="utf-8")
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), FakeRealm))
        self.server.daemon_threads = True
        self.world = self.server.world = World()
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.said, self.now = [], 1000.0
        self.realm = access.Realm(f"http://127.0.0.1:{self.server.server_port}", "mcp", "reader",
                                  self.folder / "secret", timeout=3)
        self.directory = access.Directory(self.realm, self.folder, lambda **e: self.said.append(e),
                                          clock=lambda: self.now)

    def write(self, rules=None, suspended=None):
        for name, text in (("rules", rules), ("suspended", suspended)):
            if text is not None:
                (self.folder / f"{name}.toml").write_text(text, encoding="utf-8")

    def tools(self, uid, company="acme", server="inventory"):
        return access.allowed(self.directory.current(), server, company, uid)

    def refused(self):
        with self.assertRaises(access.Refused):
            self.directory.current()

    def test_reads_users_groups_and_nested_members(self):
        self.world.user("a").user("b").user("off", enabled=False).user("none", company=None)
        self.world.user("two", attributes={"company": ["acme", "other"]}).user("bad", company="unknown")
        self.world.group("/acme").group("/acme/sales", "b", "off", "none", "two", "bad")
        self.world.group("/acme/sales/emea", "a").group("/other-top level")
        self.directory.refresh()
        self.assertEqual(set(self.directory.snapshot.members), {"a", "b"})
        self.assertEqual(self.tools("a"), ["lookup"])
        self.assertEqual(self.tools("b"), ["lookup"])
        self.assertEqual(self.tools("a", company="other"), [])
        self.assertEqual(self.tools("a", server="other"), [])
        self.assertEqual(self.tools("missing"), [])
        self.assertEqual(self.said, [{"event": "directory", "state": "current", "members": 2}])

    def test_membership_in_another_company_grants_nothing(self):
        self.world.user("a").group("/acme/sales", "a").group("/other/sales", "a")
        self.world.groups[0]["path"], self.world.groups[1]["path"] = "/acme", "/other"
        self.write(RULES.replace("/acme/sales", "/acme"))
        self.directory.refresh()
        self.assertNotIn("a", self.directory.snapshot.members)

    def test_a_move_between_denied_groups_never_opens(self):
        self.write(RULES + "".join(RULES.replace("/acme/sales", f"/acme/{g}").replace("allow", "deny") for g in "xy"))
        self.world.user("a").group("/acme").group("/acme/sales", "a")
        self.world.group("/acme/y").group("/acme/y/deep", "a").group("/acme/x")
        self.directory.refresh()
        self.assertEqual(self.tools("a"), [])
        # Each move lands inside a round: the new group was already read, the old one not yet. The groups
        # are read as g0, g1, g2, g4, g3.
        for old, new in (("g3", "g4"), ("g4", "g2")):
            self.world.moves = {f"groups/{old}/members": lambda: self.world.joined.update({old: [], new: ["a"]})}
            self.directory.refresh()
            self.assertEqual(self.world.moves, {})
            self.assertEqual(self.tools("a"), [])

    def test_many_changes_at_once_wait_their_turn_without_tools(self):
        self.world.group("/acme").group("/acme/sales")
        self.directory.refresh()
        for uid in "abc":
            self.world.user(uid)
        self.world.joined["g1"] = list("abc")
        for expected in (2, 3):
            with mock.patch.object(access, "MAX_CHANGED", 2):
                self.directory.refresh()
            self.assertEqual(sum(self.tools(uid) == ["lookup"] for uid in "abc"), expected)

    def test_a_grant_and_a_loss_take_one_read(self):
        self.world.user("a").group("/acme").group("/acme/sales")
        self.directory.refresh()
        self.world.joined["g1"] = ["a"]
        self.directory.refresh()
        self.assertEqual(self.tools("a"), ["lookup"])
        self.world.joined["g1"] = []
        self.directory.refresh()
        self.assertEqual(self.tools("a"), [])

    def test_a_deny_covers_groups_no_rule_can_name(self):
        self.write(RULES + RULES.replace("/acme/sales", "/acme/x").replace("allow", "deny"))
        self.world.user("a").group("/acme").group("/acme/sales", "a").group("/acme/x").group("/acme/x/odd ", "a")
        self.directory.refresh()
        self.assertEqual(self.tools("a"), [])

    def test_a_group_without_its_path_fails_the_read(self):
        for path in (None, "", "sales", "/", 3):
            with self.subTest(path):
                self.server.world = World().user("a").group("/acme", "a")
                self.directory.snapshot = self.directory.last = None
                self.server.world.override = {"groups": ([{"id": "g0", "path": path, "subGroupCount": 0}], 200)}
                self.directory.refresh()
                self.refused()

    def test_an_incomplete_answer_never_lifts_a_denial(self):
        self.write(RULES + RULES.replace("/acme/sales", "/acme/x").replace("allow", "deny"))
        self.world.user("a").group("/acme").group("/acme/sales", "a").group("/acme/x", "a")
        self.directory.refresh()
        self.assertEqual(self.tools("a"), [])
        pathless = {"id": "g2", "subGroupCount": 1}
        self.world.override = {"groups/g0/children": ([self.world.groups[1], pathless], 200)}
        self.directory.refresh()
        self.assertEqual(self.said[-1]["reason"], "identity: a group without its path")
        self.assertEqual(self.tools("a"), [])

    def test_rules_and_suspensions_come_from_one_version(self):
        # The mount as the kubelet lays it out: a grant ends in the version that lifts the suspension.
        self.world.user("a").group("/acme").group("/acme/sales", "a")
        for name, rules, suspended in (("v1", RULES, 'companies = ["acme"]\n'), ("v2", "rule = []\n", NOBODY)):
            (self.folder / name).mkdir()
            (self.folder / name / "rules.toml").write_text(rules, encoding="utf-8")
            (self.folder / name / "suspended.toml").write_text(suspended, encoding="utf-8")
        (self.folder / "..data").mkdir()
        version, real, read = ["v1"], os.path.realpath, access.read_rules

        def resolve(path):
            return str(self.folder / version[0]) if Path(path).name == "..data" else real(path)

        for down, deleted in ((False, False), (True, False), (False, True)):
            asked = []

            def swap(path):
                asked.append(Path(path).parent.name)
                out = read(path)
                if version[0] == "v1":
                    version[0] = "v2"
                    if deleted:
                        shutil.rmtree(self.folder / "v1")
                return out

            self.world.override = {"users": ([], 500)} if down else {}
            with self.subTest(down=down, deleted=deleted), mock.patch.object(access.os.path, "realpath", resolve), \
                    mock.patch.object(access, "read_rules", swap):
                version[0] = "v1"
                self.directory.refresh()
                self.assertEqual(self.tools("a"), [])
                self.assertEqual(asked, ["v1", "v2"] if deleted else ["v1"])

    def test_each_list_is_one_read(self):
        # Two reads of one list could miss a member of a denied group that moved between them.
        self.world.user("a").group("/acme", "a")
        self.realm.members()
        paths = [urlsplit(p).path for p in self.world.paths]
        self.assertEqual(len(paths), len(set(paths)))

    def test_too_many_users_are_refused_not_cut(self):
        for limit in ("MAX_USERS", "MAX_GROUPS"):
            with self.subTest(limit), mock.patch.object(access, limit, 1):
                self.server.world = World().user("a").user("b").group("/acme").group("/other")
                self.directory.snapshot = self.directory.last = None
                self.directory.refresh()
                self.refused()
                self.assertIn("more than 1", self.said[-1]["reason"])

    def test_unexpected_answers_keep_the_old_membership_until_it_is_too_old(self):
        self.world.user("a").group("/acme").group("/acme/sales", "a")
        self.directory.refresh()
        for path, answer in {"users": ({}, 200), "groups": (b"nonsense", 200), "groups/g0/children": ([{}], 200),
                             "groups/g1/members": ([], 403)}.items():
            with self.subTest(path):
                self.world.override = {path: answer}
                self.now = 1050
                self.directory.refresh()
                self.assertEqual(self.tools("a"), ["lookup"])
                self.assertEqual(self.said[-1]["state"], "failing")
        # The age counts from the last good read, not from the failed ones.
        self.now = 1090
        self.assertEqual(self.tools("a"), ["lookup"])
        self.now = 1090.1
        self.refused()
        self.world.override = {}
        self.directory.refresh()
        self.assertEqual(self.tools("a"), ["lookup"])
        self.assertEqual(self.said[-1]["state"], "current")

    def test_suspension_and_rules_apply_while_the_identity_server_is_down(self):
        self.world.user("a").group("/acme").group("/acme/sales", "a")
        self.directory.refresh()
        self.world.override = {"users": ({}, 500)}
        self.write(suspended='companies = ["acme"]\n')
        self.directory.refresh()
        self.assertEqual(self.tools("a"), [])
        self.write(rules="rule = []\n", suspended=NOBODY)
        self.directory.refresh()
        self.assertEqual(self.tools("a"), [])

    def test_unreadable_rules_refuse_at_once(self):
        self.world.user("a").group("/acme").group("/acme/sales", "a")
        good = {"rules": RULES, "suspended": NOBODY}
        for name, text in (("rules", "rule = ["), ("rules", ""), ("rules", RULES + "extra = 1\n"),
                           ("rules", RULES.replace('"allow"', '"maybe"')), ("rules", RULES.replace("/acme", "acme")),
                           ("rules", RULES.replace('"lookup"', '"look up"')), ("rules", "rule = [1]\n"),
                           ("rules", RULES.replace("/acme/sales", "/unknown")), ("rules", "rule = 1\nother = 2\n"),
                           ("rules", "rule = " + "[" * 100_000), ("rules", "rule = " + "9" * 5000),
                           ("suspended", "companies = " + "[" * 100_000),
                           ("suspended", "companies = [1]\n"), ("suspended", ""),
                           ("suspended", 'companies = ["ACME"]\n')):
            with self.subTest(name=name, text=text):
                self.write(**good)
                self.directory.refresh()
                self.assertEqual(self.tools("a"), ["lookup"])
                self.write(**{name: text})
                self.directory.refresh()
                self.refused()
                self.assertIn(name + ".toml", self.said[-1]["reason"])
        self.write(**good)
        (self.folder / "suspended.toml").unlink()
        self.directory.refresh()
        self.refused()

    def test_a_wrong_or_missing_secret_is_reported_without_it(self):
        for text in ("wrong", None):
            with self.subTest(text):
                if text:
                    (self.folder / "secret").write_text(text, encoding="utf-8")
                else:
                    (self.folder / "secret").unlink()
                self.directory.refresh()
                self.refused()
        self.assertEqual([e["reason"] for e in self.said], ["identity: answered 401", "client secret: cannot be read"])

    def test_a_silent_identity_server_times_out(self):
        quiet = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        realm = access.Realm(f"http://127.0.0.1:{quiet.getsockname()[1]}", "mcp", "reader", self.folder / "secret",
                             timeout=0.2)
        with self.assertRaisesRegex(access.Refused, "no answer"):
            realm.members()

    def test_the_loop_survives_an_unforeseen_error(self):
        calls = []

        class Odd:
            def members(self, last=None):
                calls.append(1)
                if len(calls) == 1:
                    raise KeyError("a user's name")
                directory.stop.set()
                return {}

        directory = access.Directory(Odd(), self.folder, lambda **e: self.said.append(e), every=0)
        directory.run()
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.said[0]["reason"], "unexpected KeyError")


class DecisionTest(unittest.TestCase):
    def test_matches_the_offline_evaluator(self):
        random.seed(205)
        names = ["ops", "ops-west", "emea", "a b", "é"]
        for _ in range(400):
            def path(tenant):
                return "/".join(["", tenant, *random.choices(names, k=random.randrange(4))])
            rules = [{"server": random.choice(["s1", "s2"]), "tool": random.choice(["t1", "t2", "t3"]),
                      "group": path(random.choice(["acme", "other"])), "effect": random.choice(["allow", "allow", "deny"])}
                     for _ in range(random.randrange(8))]
            rows = [{"company": random.choice(["acme", "other"]), "subject": f"u{n}", "active": random.random() < .9}
                    for n in range(3)]
            for row in rows:
                row["groups"] = [path(row["company"]) for _ in range(random.randrange(4))]
            suspended = random.choice([[], [], ["acme"]])
            policy = Policy({"rule": rules}, lambda: {"suspended_companies": suspended, "member": rows})
            with tempfile.TemporaryDirectory() as folder:
                file = Path(folder, "rules.toml")
                file.write_text("rule = []\n" if not rules else "".join(
                    "[[rule]]\n" + "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in r.items())
                    for r in rules), encoding="utf-8")
                parsed = access.read_rules(file)
            members = {r["subject"]: access.Member(r["company"], frozenset(access.group_path(g) for g in r["groups"]))
                       for r in rows if r["active"]}
            snapshot = access.Snapshot(members, parsed, frozenset(suspended), 0)
            for tenant in ("acme", "other"):
                for subject in ("u0", "u1", "u2", "u9"):
                    for server in ("s1", "s2"):
                        self.assertEqual(access.allowed(snapshot, server, tenant, subject),
                                         policy.tools(tenant, subject, server))


class ServiceTest(unittest.TestCase):
    ASKED = {"server": "inventory", "company": "acme", "subject": "a", "method": "tools/call", "tool": "lookup"}

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = access.Directory(None, folder, None)
        self.records = folder / "audit"
        self.records.mkdir()
        records = access.trail.Trail(self.records, 30, lambda **e: None)
        self.addCleanup(records.close)
        rules = {("acme", "inventory"): {"lookup": [(("acme",), True)]}}
        members = {"a": access.Member("acme", frozenset({("acme",)}))}
        directory.snapshot = access.Snapshot(members, rules, frozenset(), time.monotonic())
        self.directory = directory
        self.server = self.enterContext(access.Server(("127.0.0.1", 0), directory, records))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(self.connection.close)

    def listen(self, address, taken):
        if address[1] == taken:
            raise OSError(98, "Address already in use")
        return mock.Mock()

    def send(self, body, method="POST", path="/v1/decision", **headers):
        self.connection.request(method, path, body, headers)
        response = self.connection.getresponse()
        return response.status, response.read()

    def test_the_metrics_port_shows_the_audit_volume_and_nothing_else(self):
        server = self.enterContext(access.Server(("127.0.0.1", 0), self.directory, self.server.trail, access.Metrics))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.shutdown)

        def ask(path="/metrics", method="GET"):
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as c:
                c.request(method, path)
                r = c.getresponse()
                return r.status, r.read().decode()

        self.send(json.dumps(self.ASKED))
        disk = mock.Mock(total=1000, free=150)
        with mock.patch.object(access.shutil, "disk_usage", return_value=disk) as usage:
            for trouble, healthy in ((None, 1), ("cannot write: OSError", 0)):
                self.server.trail.trouble = trouble
                self.assertEqual(ask(), (200, f"# TYPE access_audit_healthy gauge\naccess_audit_healthy {healthy}\n"
                                              "# TYPE access_audit_free_bytes gauge\naccess_audit_free_bytes 150\n"
                                              "# TYPE access_audit_size_bytes gauge\naccess_audit_size_bytes 1000\n"))
            usage.assert_called_with(self.records)
            usage.side_effect = OSError(5, "io")
            # The space cannot be read, whether the trail takes records or not.
            self.server.trail.trouble = None
            self.assertEqual(self.send(json.dumps(self.ASKED))[0], 200)
            self.assertEqual(ask(), (200, "# TYPE access_audit_healthy gauge\naccess_audit_healthy 1\n"))
            with mock.patch.object(self.server.trail, "sync", side_effect=OSError(28, "full")):
                self.assertEqual(self.send(json.dumps(self.ASKED))[0], 503)
            self.assertEqual(ask(), (200, "# TYPE access_audit_healthy gauge\naccess_audit_healthy 0\n"))
        # The replica that cannot write is not ready, and its metrics still say why.
        self.assertEqual(self.send(None, "GET", "/readyz")[0], 503)
        self.assertIn("access_audit_healthy 0\n", ask()[1])
        # A client that never finishes its request holds up neither port.
        with socket.create_connection(("127.0.0.1", server.server_port)) as slow:
            slow.sendall(b"GET /metrics HTTP/1.1\r\n")
            self.assertEqual((ask()[0], self.send(None, "GET", "/readyz")[0]), (200, 503))
        # Copies outside the cluster: nothing until they are set up, then the last complete one.
        self.assertNotIn("access_audit_copied_seconds", ask()[1])
        (self.records / "copied").mkdir()
        state = self.records / "copied" / "state.json"
        for text, value in (('{"asked": 1700000000.9, "caught_up": null}', 1700000000),
                            ('{"asked": 1700000000, "caught_up": 1700000900}', 1700000900), ("{", 0), ("[]", 0)):
            state.write_text(text, encoding="utf-8")
            self.assertIn(f"access_audit_copied_seconds {value}\n", ask()[1])
        # Neither port answers the other's questions.
        self.assertEqual(ask("/readyz")[0], 404)
        self.assertEqual(ask("/v1/decision", "POST")[0], 501)
        self.assertEqual(self.send(None, "GET", "/metrics")[0], 404)

    def test_answers_with_a_list_on_one_connection(self):
        for asked, tools in ((self.ASKED, ["lookup"]), (self.ASKED | {"subject": "b"}, []),
                             (self.ASKED | {"company": ""}, []), (self.ASKED | {"method": "", "tool": ""}, ["lookup"])):
            status, body = self.send(json.dumps(asked))
            self.assertEqual((status, json.loads(body)), (200, {"tools": tools}))

    def rows(self):
        return [json.loads(line) for p in access.trail.files(self.records) for line in p.read_bytes().splitlines()]

    def test_each_call_is_recorded_before_its_answer(self):
        for asked, decision in ((self.ASKED, "allowed"), (self.ASKED | {"subject": "b"}, "refused"),
                                (self.ASKED | {"tool": "other"}, "refused")):
            before = len(self.rows())
            self.assertEqual(self.send(json.dumps(asked))[0], 200)
            (row,) = self.rows()[before:]
            self.assertEqual({k: row[k] for k in ("company", "subject", "server", "tool", "decision")},
                             {k: asked[k] for k in ("company", "subject", "server", "tool")} | {"decision": decision})
        self.send(json.dumps(self.ASKED | {"method": "tools/list", "tool": ""}))
        self.assertEqual(len(self.rows()), 3)

    def test_a_call_that_cannot_be_recorded_is_refused_and_listing_is_not(self):
        def full(handle):
            raise OSError(28, "full")

        good, self.server.trail.sync = self.server.trail.sync, full
        self.assertEqual(self.send(json.dumps(self.ASKED)), (503, b""))
        self.assertEqual(self.send(None, "GET", "/readyz"), (503, b""))
        self.assertEqual(self.send(json.dumps(self.ASKED | {"method": "tools/list", "tool": ""}))[0], 200)
        self.server.trail.sync = good
        self.assertEqual(self.send(json.dumps(self.ASKED))[0], 200)
        self.assertEqual(self.send(None, "GET", "/readyz"), (200, b""))
        self.assertEqual(len(self.rows()), 1)

    def test_malformed_questions_are_refused_without_detail(self):
        for body in ("", "[]", "nonsense", "[" * 5000, json.dumps(self.ASKED | {"more": "x"}),
                     json.dumps(self.ASKED | {"company": None}), json.dumps(self.ASKED | {"server": "a b"}),
                     json.dumps(self.ASKED | {"tool": ""}), json.dumps(self.ASKED | {"tool": "x" * 257}),
                     json.dumps(self.ASKED | {"subject": "x" * 257}), json.dumps({"server": "inventory"})):
            with self.subTest(body[:40]):
                self.assertEqual(self.send(body), (400, b""))
        self.assertEqual(self.send(json.dumps(self.ASKED), path="/other"), (404, b""))
        # Only announced: the service answers without reading it, and unread bytes can reset the connection.
        self.assertEqual(self.send(None, **{"Content-Length": "20000"}), (400, b""))

    def test_readiness_follows_the_directory(self):
        self.assertEqual(self.send(None, "GET", "/readyz"), (200, b""))
        self.directory.max_age = -1
        self.assertEqual(self.send(None, "GET", "/readyz"), (503, b""))
        self.assertEqual(self.send(json.dumps(self.ASKED)), (503, b""))
        self.assertEqual(self.rows()[-1]["decision"], "refused")
        self.assertEqual(self.send(None, "GET", "/livez"), (200, b""))

    def test_invalid_rules_close_the_running_service_at_the_next_read(self):
        self.assertEqual(self.send(json.dumps(self.ASKED))[0], 200)
        (self.directory.folder / "rules.toml").write_text("rule = " + "[" * 100_000, encoding="utf-8")
        self.directory.say = lambda **e: None
        self.directory.refresh()
        self.assertEqual(self.send(None, "GET", "/readyz"), (503, b""))
        self.assertEqual(self.send(json.dumps(self.ASKED)), (503, b""))
        self.assertEqual([r["decision"] for r in self.rows()], ["allowed", "refused"])

    def test_an_unforeseen_failure_is_logged_without_the_question(self):
        said = []
        with mock.patch.object(access, "say", lambda **e: said.append(e)), \
                mock.patch.object(access, "allowed", side_effect=KeyError("a user's name")):
            with self.assertRaises((OSError, HTTPException)):
                self.send(json.dumps(self.ASKED))
        self.assertEqual(said, [{"event": "request", "state": "failed", "reason": "KeyError"}])

    def test_the_program_starts_closed_and_reports_missing_settings(self):
        done = subprocess.run([sys.executable, "-IB", str(PROGRAM)], capture_output=True, text=True, timeout=20,
                              env={k: v for k, v in os.environ.items() if not k.startswith("ACCESS_")})
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("ACCESS_IDENTITY_URL", done.stderr)
        audit = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with socket.create_server(("127.0.0.1", 0)) as s, socket.create_server(("127.0.0.1", 0)) as t:
            port, metrics = s.getsockname()[1], t.getsockname()[1]
        env = dict(os.environ, ACCESS_IDENTITY_URL="http://127.0.0.1:9", ACCESS_REALM="mcp", ACCESS_CLIENT="reader",
                   ACCESS_SECRET_FILE="none", ACCESS_RULES="none", ACCESS_PORT=str(port),
                   ACCESS_METRICS_PORT=str(metrics), ACCESS_ADDRESS="127.0.0.1", ACCESS_AUDIT=str(audit), ACCESS_AUDIT_DAYS="30")
        with subprocess.Popen([sys.executable, "-IB", str(PROGRAM)], env=env, stdout=subprocess.PIPE, text=True) as p:
            try:
                self.assertEqual(json.loads(p.stdout.readline())["state"], "failing")
                self.connection = HTTPConnection("127.0.0.1", port, timeout=5)
                self.assertEqual(self.send(None, "GET", "/readyz"), (503, b""))
                self.assertEqual(self.send(json.dumps(self.ASKED)), (503, b""))
                self.connection.close()
                with closing(HTTPConnection("127.0.0.1", metrics, timeout=5)) as c:
                    c.request("GET", "/metrics")
                    self.assertIn(b"access_audit_healthy 1\n", c.getresponse().read())
                self.assertTrue((audit / "copied").is_dir())
            finally:
                p.terminate()
        threads = threading.active_count()
        for taken in (port, metrics):
            # Windows lets a second program take a port that is in use.
            with contextlib.ExitStack() as stack:
                if os.name == "posix":
                    stack.enter_context(socket.create_server(("127.0.0.1", taken)))
                else:
                    stack.enter_context(mock.patch.object(access, "Server", lambda at, *_, taken=taken: self.listen(at, taken)))
                said = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                self.assertEqual(access.main(env), 1)
            self.assertRegex(said.getvalue(), rf"^access: cannot listen on port {taken}: [^\n]+\n$")
            self.assertEqual(threading.active_count(), threads, "the audit writer goes on")
        (audit / "9999-01-01.jsonl").write_text("{}\n", encoding="utf-8")
        done = subprocess.run([sys.executable, "-IB", str(PROGRAM)], capture_output=True, text=True, timeout=20, env=env)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("audit trail: 9999-01-01.jsonl line 1", done.stderr)


if __name__ == "__main__":
    unittest.main()
