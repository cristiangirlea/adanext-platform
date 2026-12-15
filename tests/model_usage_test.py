"""Compare local model estimates with provider reports using synthetic messages."""
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import queue
import threading
import unittest

from modules.gateway.admin import model_route as route
from modules.gateway.admin.model_quota import MAX_COUNT, ValkeyQuota
from model_route_test import CHAT, SCOPES, serving
from model_stream_test import DONE, FIRST, LAST
from platformctl.registry import load
from support import ROOT


COUNT = "/v1/messages/count_tokens"
REPORT = {"prompt_tokens": 26, "completion_tokens": 2, "total_tokens": 28, "details": "private"}


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        server = self.server
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.calls.append((self.path, self.headers, data))
        status, media = 200, "application/json"
        if self.path == COUNT:
            if server.stall:
                server.release.wait()
                return
            status, media, body = server.count
        elif data["stream"]:
            media = "text/event-stream"
            trailer = {"model": server.model, "choices": [], "usage": server.usage}
            frame = b"data: " + json.dumps(trailer).encode() + b"\n\n"
            body = FIRST + LAST + frame * server.frames + server.end
        else:
            status = server.status
            body = json.dumps({"model": server.model, "usage": server.usage, "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": "Answer"}}]}).encode()
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class UsageTest(unittest.TestCase):
    def setUp(self):
        p = self.provider = ThreadingHTTPServer((route.LOOPBACK, 0), Provider)
        p.calls = []
        p.stall = False
        p.release = threading.Event()
        self.addCleanup(p.release.set)
        p.model = "summary-test"
        p.count = (200, "application/json", b'{"input_tokens":25}')
        p.status, p.frames, p.end, p.usage = 200, 1, DONE, REPORT
        self.enterContext(serving(p))
        self.costs = []
        self.decision = 0
        self.events = queue.Queue()
        counter = route.LlamaCppCounter("fixture", p.model, p.server_port)
        book = load(Path(ROOT, "config", "registry.example.toml"))
        self.gateway = self.enterContext(serving(route.LocalRoute(
            book, SCOPES.get, {"fixture": p.server_port}, sink=self.events.put,
            quota=ValkeyQuota(self.reserve, counter, 16))))

    def reserve(self, *args):
        self.costs.append(args[-2])
        if self.decision is None:
            raise TimeoutError
        return self.decision

    def post(self, outcome="completed", status=200, caller="demo-test", **kwargs):
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + caller}
        with closing(HTTPConnection(route.LOOPBACK, self.gateway.server_port, timeout=4)) as client:
            client.request("POST", route.CHAT, json.dumps({**CHAT, **kwargs}), headers)
            with client.getresponse() as response:
                raw = response.read()
                self.assertEqual(response.status, status)
        event = self.events.get(timeout=3)
        self.assertEqual(event["outcome"], outcome)
        for word in (b"private", b"usage", b"tokens", b"summary-test"):
            self.assertNotIn(word, raw)
        for word in ("private", "Synthetic", "Answer", "summary-test", "demo-test"):
            self.assertNotIn(word, str(event))
        if kwargs.get("stream"):
            self.assertEqual(raw.endswith(DONE), outcome == "completed")
        if outcome == "completed":
            if kwargs.get("stream"):
                expected = b""
                for delta, reason in (({"role": "assistant", "content": "Hello "}, None), ({}, "stop")):
                    frame = {"object": "chat.completion.chunk", "model": "summary", "choices": [
                        {"index": 0, "delta": delta, "finish_reason": reason}]}
                    expected += b"data: " + json.dumps(frame).encode() + b"\n\n"
                self.assertEqual(raw, expected + b"data: [DONE]\n\n")
            else:
                self.assertEqual(json.loads(raw), {
                    "object": "chat.completion", "model": "summary", "choices": [
                        {"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "Answer"}}]})
        return event

    def test_reserve_once_and_record_actual_counts_even_when_the_estimate_differs(self):
        for stream in (False, True):
            event = self.post(stream=stream)
            self.assertEqual(event["reserved"], {"input_tokens": 25, "output_tokens": 16})
            self.assertEqual(event["reported"], {"input_tokens": 26, "output_tokens": 2})
            count, chat = self.provider.calls
            self.assertEqual(count[0], COUNT)
            self.assertNotIn("Authorization", count[1])
            self.assertEqual(count[2], {"model": "summary-test", "messages": CHAT["messages"]})
            self.assertEqual(chat[0], route.CHAT)
            self.assertEqual(chat[2]["max_tokens"], 16)
            self.assertEqual(chat[2].get("stream_options"), {"include_usage": True} if stream else None)
            self.provider.calls.clear()
        self.assertEqual(self.costs, [41, 41])

    def test_counter_configuration(self):
        for port, timeout in ((0, 1), (65536, 1), (True, 1), (1, 0), (1, 301), (1, True)):
            with self.assertRaises(ValueError):
                route.LlamaCppCounter("fixture", "summary-test", port, timeout)

    def test_reject_before_counting(self):
        self.post("unauthenticated", 401, caller="unknown")
        self.post("route_denied", 403, model="unknown")
        self.post("quota_unavailable", 503, model="draft")
        self.post("request_too_large", 413, messages=[{"role": "user", "content": "z" * route.MAX_BODY}])
        self.gateway.providers["fixture"] = 1
        self.post("quota_unavailable", 503)
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.costs, [])

    def test_unavailable_or_invalid_count_stops_before_reservation(self):
        good = self.provider.count[2]
        for result in [(429, "application/json", good), (200, "text/plain", good),
                       (200, "application/json", b'{"error":"private","input_tokens":3}'),
                       (200, "application/json", good + b" " * 8192),
                       (200, "application/json", b'{"input_tokens":3,"input_tokens":1}')]:
            self.provider.count = result
            self.post("quota_unavailable", 503)
        for bad in (True, 0, -1, MAX_COUNT + 1, "10", None, 1.5):
            self.provider.count = (200, "application/json", json.dumps({"input_tokens": bad}).encode())
            self.post("quota_unavailable", 503)
        self.assertFalse(self.costs)
        self.assertTrue(all(call[0] == COUNT for call in self.provider.calls))

    def test_count_timeout_stops_before_reservation(self):
        p = self.provider
        p.stall = True
        counter = route.LlamaCppCounter("fixture", p.model, p.server_port, timeout=0.3)
        self.gateway.quota = ValkeyQuota(self.reserve, counter, 16)
        self.post("quota_unavailable", 503, stream=True)
        self.assertEqual([x[0] for x in p.calls], [COUNT])
        self.assertFalse(self.costs)

    def test_store_timeout_and_request_limit_stop_before_generation(self):
        for decision, outcome, status in ((None, "quota_unavailable", 503), (1, "request_limit", 429)):
            self.decision = decision
            event = self.post(outcome, status, stream=True)
            self.assertNotIn("reserved", event)
            self.assertNotIn("reported", event)
        self.assertEqual(self.costs, [41, 41])
        self.assertEqual([x[0] for x in self.provider.calls], [COUNT, COUNT])

    def test_denial_and_upstream_throttling(self):
        self.decision = 2
        self.assertNotIn("reserved", self.post("token_limit", 429))
        self.assertEqual([x[0] for x in self.provider.calls], [COUNT])
        self.decision = 0
        self.provider.status = 429
        event = self.post("provider_rate_limited", 429)
        self.assertIn("reserved", event)
        self.assertNotIn("reported", event)
        self.assertEqual(self.costs, [41, 41])

    def test_incomplete_or_inconsistent_usage_is_never_inferred(self):
        for stream in (False, True):
            for bad in (None, {}, {"prompt_tokens": 3}, dict(REPORT, total_tokens=29),
                        {"prompt_tokens": True, "completion_tokens": 2},
                        {"prompt_tokens": 25, "completion_tokens": False},
                        {"prompt_tokens": 25, "completion_tokens": -1},
                        {"prompt_tokens": 0, "completion_tokens": 2},
                        {"prompt_tokens": MAX_COUNT, "completion_tokens": 1},
                        {"prompt_tokens": 25, "completion_tokens": MAX_COUNT + 1}):
                self.provider.usage = bad
                self.assertNotIn("reported", self.post(stream=stream))
        self.provider.frames = 0
        self.assertNotIn("reported", self.post(stream=True))

    def test_zero_generated_tokens_and_optional_total(self):
        self.provider.usage = {"prompt_tokens": 25, "completion_tokens": 0}
        self.assertEqual(self.post()["reported"], {"input_tokens": 25, "output_tokens": 0})

    def test_require_complete_stream_with_at_most_one_matching_trailer(self):
        for model, frames, end in (("elsewhere", 1, DONE), ("summary-test", 2, DONE),
                                   ("summary-test", 1, b"")):
            self.provider.model, self.provider.frames, self.provider.end = model, frames, end
            event = self.post("provider_error", stream=True)
            self.assertNotIn("reported", event)
            self.assertIn("reserved", event)
