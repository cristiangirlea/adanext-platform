"""Only verified and explicitly bound workloads can reach the local model adapter."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from queue import Queue
import unittest

from modules.gateway.admin.model_identity import Binding, WorkloadBindings
from modules.gateway.admin.model_quota import ValkeyQuota
from modules.gateway.admin.model_route import LocalRoute, Scope, CHAT as PATH, LOOPBACK
from platformctl.registry import load
from model_route_test import CHAT, Provider, serving
from model_stream_test import DONE, FIRST, LAST
from support import ROOT


ISSUER = "https://auth.example.invalid/realms/workloads"
AUDIENCE = "https://models.example.invalid"
CLAIMS = dict(iss=ISSUER, aud=AUDIENCE, sub="worker-001", azp="notes-client", company="acme")
TEST = Binding("worker-001", "notes-client", Scope("acme", "notes", "test"))
LIVE = Binding("worker-002", "live-client", Scope("acme", "notes", "live"))


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.book = load(Path(ROOT, "config", "registry.example.toml"))

    def bind(self, bindings=(TEST, LIVE), **options):
        args = dict(issuer=ISSUER, audience=AUDIENCE, verify=lambda _: CLAIMS)
        return WorkloadBindings(self.book, bindings, **(args | options))

    def test_validate_entire_configuration(self):
        for bindings in (None, [], [TEST, TEST], [TEST, None],
                         [TEST, Binding(TEST.subject, LIVE.client, LIVE.scope)],
                         [TEST, Binding("", LIVE.client, LIVE.scope)],
                         [TEST, Binding(LIVE.subject, " ", LIVE.scope)],
                         [TEST, Binding(LIVE.subject, LIVE.client, Scope("acme", [], "test"))],
                         [TEST, Binding(LIVE.subject, LIVE.client, None)]):
            with self.assertRaises(ValueError):
                self.bind(bindings)
        for key in ("company", "application", "environment"):
            scope = Scope(**(vars(LIVE.scope) | {key: "absent"}))
            with self.assertRaises(ValueError):
                self.bind([TEST, Binding(LIVE.subject, LIVE.client, scope)])
        for options in (dict(verify=None), dict(issuer=""), dict(audience="  "), dict(audience=[])):
            with self.assertRaises(ValueError):
                self.bind(**options)

    def test_snapshot_and_fresh_verification(self):
        rows = [TEST]
        results = iter([dict(CLAIMS, aud=[AUDIENCE]), None])
        auth = self.bind(rows, verify=lambda _: next(results))
        rows.clear()
        self.assertEqual(auth("fixture"), TEST.scope)
        self.assertIsNone(auth("fixture"))

    def test_incomplete_or_wrong_token_context(self):
        for key in CLAIMS:
            for bad in (None, False, {}, "", "  "):
                self.assertIsNone(self.bind(verify=lambda _: dict(CLAIMS, **{key: bad}))("fixture"))
            partial = CLAIMS.copy()
            del partial[key]
            self.assertIsNone(self.bind(verify=lambda _: partial)("fixture"))
        for bad in (False, [], "claims", dict(CLAIMS, iss=ISSUER + "/"),
                    dict(CLAIMS, aud="mcp"), dict(CLAIMS, aud=[AUDIENCE, "mcp"]),
                    dict(CLAIMS, aud=[])):
            self.assertIsNone(self.bind(verify=lambda _: bad)("fixture"))

    def start(self):
        self.provider = self.enterContext(serving(ThreadingHTTPServer((LOOPBACK, 0), Provider)))
        self.provider.calls = []
        self.provider.code = 200
        self.provider.media = "application/json"
        self.provider.body = None
        self.provider.extra = 0
        self.provider.delay = False
        self.reservations = []
        quota = ValkeyQuota(lambda *a: self.reservations.append(a) or 0, lambda *_: 3, 10)
        self.events = Queue()

        def verify(value):
            if value == "offline":
                raise RuntimeError("private diagnostic")
            return self.identities.get(value)

        self.identities = {"worker-test": CLAIMS, "worker-live": dict(CLAIMS, sub=LIVE.subject, azp=LIVE.client)}
        auth = self.bind(verify=verify)
        server = LocalRoute(self.book, auth, {"fixture": self.provider.server_port},
                            quota=quota, sink=self.events.put)
        self.port = self.enterContext(serving(server)).server_port

    def post(self, caller, expected, outcome, **changes):
        with closing(HTTPConnection(LOOPBACK, self.port, timeout=5)) as client:
            client.request("POST", PATH, json.dumps(CHAT | changes),
                           {"Authorization": "Bearer " + caller, "Content-Type": "application/json"})
            with client.getresponse() as res:
                raw = res.read()
                event = self.events.get(timeout=3)
                self.assertEqual((res.status, event["status"], event["outcome"]), (expected, expected, outcome))
                self.assertEqual(res.getheader("X-Trace-Id"), event["trace_id"])
        for private in (caller, TEST.subject, TEST.client, LIVE.subject, LIVE.client, "private diagnostic"):
            self.assertNotIn(private, raw.decode() + json.dumps(event))
        return raw, event

    def test_bound_scope_controls_route_and_budget(self):
        self.start()
        self.identities["worker-live"].update(application="other", environment="test")
        _, first = self.post("worker-live", 200, "completed")
        self.assertEqual(first["environment"], "live")
        self.provider.body = FIRST + LAST + DONE
        self.provider.media = "text/event-stream"
        raw, second = self.post("worker-test", 200, "completed", stream=True)
        self.assertTrue(raw.endswith(DONE))
        self.assertEqual(second["environment"], "test")
        self.assertEqual(len(self.reservations), 2)
        self.assertNotEqual(self.reservations[0][2], self.reservations[1][2])
        self.assertEqual([body["model"] for _, _, body in self.provider.calls], ["summary-live", "summary-test"])
        for _, headers, body in self.provider.calls:
            self.assertNotIn("Authorization", headers)
            forwarded = json.dumps([list(headers.items()), body])
            for private in ("worker-test", "worker-live", TEST.subject, TEST.client, LIVE.subject, LIVE.client):
                self.assertNotIn(private, forwarded)
            self.assertEqual(set(body), {"model", "messages", "stream", "max_tokens"})

    def test_refusals_do_not_reserve_or_dispatch(self):
        self.start()
        self.post("unknown", 401, "unauthenticated")
        self.identities["wrong-audience"] = dict(CLAIMS, aud="mcp")
        self.post("wrong-audience", 401, "unauthenticated", stream=True)
        self.post("offline", 503, "identity_unavailable")
        for key in ("sub", "azp", "company"):
            self.identities["different"] = dict(CLAIMS, **{key: "another"})
            _, event = self.post("different", 403, "route_denied", stream=True)
            self.assertNotIn("company", event)
        self.post("worker-live", 403, "route_denied", model="draft")
        self.assertFalse(self.reservations)
        self.assertFalse(self.provider.calls)
