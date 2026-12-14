"""Correlate a local provider request with exactly one content-free terminal record."""
from contextlib import closing, redirect_stderr
from http.client import HTTPConnection, HTTPResponse
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from modules.gateway.admin import model_route as route
from modules.gateway.admin.model_quota import ValkeyQuota
from platformctl.registry import load
from model_route_test import CHAT, SCOPES, Provider, serving
from model_stream_test import DONE, FIRST, LAST, ObservedRoute, Provider as StreamProvider
from support import ROOT


class TraceTest(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.ids = set()
        self.book = load(Path(ROOT, "config", "registry.example.toml"))
        self.gateway = self.enterContext(serving(ObservedRoute(self.book, SCOPES.get, {}, sink=self.events.append)))
        self.gateway.finished = threading.Event()

    def provider(self, stream=False):
        server = ThreadingHTTPServer((route.LOOPBACK, 0), StreamProvider if stream else Provider)
        self.gateway.providers["fixture"] = server.server_port
        server.calls = []
        server.release = threading.Event()
        if stream:
            server.status = 200
            server.media = "text/event-stream"
            server.sent = threading.Event()
            server.closed = threading.Event()
            server.before_headers = server.idle = False
            server.first = FIRST
            server.rest = LAST + DONE
            server.release.set()
        else:
            server.code = 200
            server.media = "application/json"
            server.body = None
            server.extra = 0
            server.delay = False
        self.addCleanup(server.release.set)
        return self.enterContext(serving(server))

    def request(self, stream=False, path=route.CHAT, caller="demo-test"):
        self.gateway.finished.clear()
        client = self.enterContext(closing(HTTPConnection(route.LOOPBACK, self.gateway.server_port, timeout=4)))
        client.request("POST", path, json.dumps(dict(CHAT, stream=stream)), {
            "Content-Type": "application/json", "Authorization": "Bearer " + caller,
            "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01", "X-Trace-Id": "client-only"})
        return client

    def check_event(self, trace_id, status, outcome, scoped=True):
        self.assertTrue(self.gateway.finished.wait(3))
        self.assertEqual(len(self.events), 1)
        record = self.events.pop()
        self.assertIsInstance(record["elapsed_ms"], int)
        self.assertGreaterEqual(record.pop("elapsed_ms"), 0)
        scope = {"company": "acme", "application": "notes", "environment": "test"} if scoped else {}
        self.assertEqual(record, {"trace_id": trace_id, "status": status, "outcome": outcome, **scope})
        self.assertRegex(trace_id, r"^[0-9a-f]{32}$")
        self.assertNotEqual(trace_id, "a" * 32)
        self.assertNotIn(trace_id, self.ids)
        self.ids.add(trace_id)

    def verify(self, status, outcome, scoped=True, **kwargs):
        with self.request(**kwargs).getresponse() as response:
            response.read()
            self.assertEqual(response.status, status)
            trace_id = response.getheader("X-Trace-Id")
        self.check_event(trace_id, status, outcome, scoped)
        return trace_id

    def test_exact_correlation_and_allowlisted_metadata_in_both_modes(self):
        for stream in (False, True):
            provider = self.provider(stream)
            for _ in range(2):
                trace_id = self.verify(200, "completed", stream=stream)
                (_, headers, _), = provider.calls
                self.assertRegex(headers["traceparent"], f"^00-{trace_id}-[0-9a-f]{{16}}-01$")
                self.assertNotIn("X-Trace-Id", headers)
                self.assertNotIn("Authorization", headers)
                provider.calls.clear()

    def test_rejected_before_registration(self):
        self.verify(404, "unknown_route", False, path="/private-note")
        self.verify(401, "unauthenticated", False, caller="unknown")
        self.verify(403, "route_denied", False, caller="demo-other")

        def unavailable(_):
            raise RuntimeError("private verifier diagnostic")

        self.gateway.authenticate = unavailable
        self.verify(503, "identity_unavailable", False)

    def test_application_limits_and_provider_failure_have_distinct_outcomes(self):
        provider = self.provider()
        for result, outcome in ((1, "request_limit"), (2, "token_limit")):
            self.gateway.quota = ValkeyQuota(lambda *args: result, lambda *args: 1, 5)
            self.verify(429, outcome)
        self.assertFalse(provider.calls)
        self.gateway.quota = None
        provider.body = b"private provider diagnostic"
        provider.code = 429
        self.verify(429, "provider_rate_limited")
        provider.code = 503
        self.verify(502, "provider_error")
        provider.delay = True
        self.gateway.io_timeout = 0.3
        self.verify(504, "provider_timeout")
        self.assertEqual(len(provider.calls), 3)

    def test_stream_error_and_deadline_keep_original_status(self):
        provider = self.provider(True)
        provider.status = 429
        self.verify(429, "provider_rate_limited", stream=True)
        provider.status = 200
        provider.rest = b"data: incomplete\n\n"
        self.verify(200, "provider_error", stream=True)
        self.gateway.io_timeout = 0.3
        provider.idle = True
        self.verify(200, "provider_timeout", stream=True)

    def test_cancel_during_stream_and_before_headers(self):
        for before in (False, True):
            provider = self.provider(True)
            provider.before_headers = before
            provider.idle = True
            with closing(self.request(stream=True)) as client:
                self.assertTrue(provider.sent.wait(2))
                trace_id = provider.calls[0][1]["traceparent"].split("-")[1]
                if not before:
                    with client.getresponse() as response:
                        self.assertEqual(response.getheader("X-Trace-Id"), trace_id)
                        self.assertTrue(response.readline().startswith(b"data: "))
            self.assertTrue(provider.closed.wait(2))
            self.check_event(trace_id, None if before else 200, "client_disconnected")

    def test_empty_provider_stream_is_an_error(self):
        provider = self.provider(True)
        provider.first = provider.rest = b""
        self.verify(502, "provider_error", stream=True)

    def test_cleanup_error_cannot_change_a_delivered_result(self):
        provider = self.provider(True)
        closed = threading.Event()
        original = HTTPResponse.__exit__

        def close(response, *args):
            original(response, *args)
            if response.getheader("X-Trace-Id") is None:
                closed.set()
                raise OSError("provider close failed")

        with patch.object(HTTPResponse, "__exit__", close):
            with self.request(stream=True).getresponse() as response:
                self.assertEqual(response.status, 200)
                body = response.read()
                self.assertTrue(body.endswith(DONE))
                self.assertNotIn(b'"error"', body)
                self.check_event(response.getheader("X-Trace-Id"), 200, "completed")
        self.assertTrue(closed.is_set())
        self.assertEqual(len(provider.calls), 1)

    def test_ids_without_sink(self):
        provider = self.provider()
        self.gateway.sink = None
        with self.request().getresponse() as response:
            self.assertEqual(response.status, 200)
            response.read()
            self.assertTrue(self.gateway.finished.wait(2))
            trace_id = response.getheader("X-Trace-Id")
            self.assertRegex(trace_id, r"^[0-9a-f]{32}$")
            self.assertEqual(provider.calls[0][1]["traceparent"].split("-")[1], trace_id)
        self.assertFalse(self.events)

    def test_failing_sink_does_not_log_or_replay(self):
        with self.assertRaises(ValueError):
            route.LocalRoute(self.book, SCOPES.get, {}, sink=False)

        def unavailable(event):
            self.events.append(event)
            raise RuntimeError("private sink diagnostic")

        self.gateway.sink = unavailable
        provider = self.provider()
        output = io.StringIO()
        with redirect_stderr(output):
            self.verify(200, "completed")
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(len(provider.calls), 1)
