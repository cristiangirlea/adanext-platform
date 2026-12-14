"""Streaming chat against two loopback HTTP listeners."""
from contextlib import closing, redirect_stderr
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socket
import threading
import unittest
from unittest.mock import patch

from modules.gateway.admin import model_route as route, model_stream as stream
from platformctl.registry import load
from model_route_test import CHAT, SCOPES, serving
from support import ROOT


def event(delta, reason=None, model="summary-test"):
    data = {"model": model, "private_field": "provider-only", "choices": [
        {"index": 0, "delta": delta, "finish_reason": reason}]}
    return b"data: " + json.dumps(data, ensure_ascii=False).encode() + b"\r\n\r\n"


FIRST = event({"role": "assistant", "content": "Hello "})
LAST = event({}, "stop")
DONE = b"data: [DONE]\n\n"


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        fixture = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        fixture.calls.append((self.path, self.headers, body))
        if not fixture.before_headers:
            self.send_response(fixture.status)
            self.send_header("Content-Type", fixture.media)
            self.end_headers()
            self.wfile.write(fixture.first)
        fixture.sent.set()
        if fixture.idle:
            self.connection.settimeout(4)
            try:
                if not self.connection.recv(1):
                    fixture.closed.set()
            except ConnectionError:
                fixture.closed.set()
            except TimeoutError:
                return
        elif fixture.release.wait(4) and fixture.rest:
            try:
                self.wfile.write(fixture.rest)
            except OSError:
                # The cancellation test closes a live transfer.
                fixture.closed.set()


class ObservedRoute(route.LocalRoute):
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.finished.set()


class StreamTest(unittest.TestCase):
    def setUp(self):
        provider = ThreadingHTTPServer((route.LOOPBACK, 0), Provider)
        provider.calls = []
        provider.status = 200
        provider.media = "text/event-stream; charset=utf-8"
        provider.before_headers = provider.idle = False
        provider.release = threading.Event()
        provider.sent = threading.Event()
        provider.closed = threading.Event()
        provider.first = FIRST
        provider.rest = LAST + DONE
        self.provider = self.enterContext(serving(provider))
        self.addCleanup(provider.release.set)
        book = load(Path(ROOT, "config", "registry.example.toml"))
        self.gateway = self.enterContext(serving(ObservedRoute(book, SCOPES.get, {"fixture": provider.server_port})))
        self.gateway.finished = threading.Event()

    def request(self, caller="demo-test", model="summary"):
        client = self.enterContext(closing(HTTPConnection(route.LOOPBACK, self.gateway.server_port, timeout=3)))
        headers = {"Content-Type": "application/json"}
        if caller:
            headers["Authorization"] = "Bearer " + caller
        client.request("POST", route.CHAT, json.dumps(dict(CHAT, model=model, stream=True)), headers)
        return client

    def read_event(self, response):
        line = response.readline()
        self.assertTrue(line.startswith(b"data: "), line)
        self.assertEqual(response.readline(), b"\n")
        return json.loads(line[6:])

    def test_first_text_arrives_before_finish(self):
        self.provider.first = b": keepalive\r\n\r\n" + FIRST
        self.provider.rest = event({"content": "λ"}) + LAST + DONE
        with self.request().getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            first = self.read_event(response)
            self.assertEqual(first, {"model": "summary", "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "Hello "}, "finish_reason": None}]})
            self.assertFalse(self.provider.release.is_set())
            self.provider.release.set()
            self.assertEqual(self.read_event(response)["choices"][0]["delta"], {"content": "λ"})
            self.assertEqual(self.read_event(response)["choices"][0]["finish_reason"], "stop")
            self.assertEqual(response.read(), DONE)
        (path, headers, body), = self.provider.calls
        self.assertEqual(path, route.CHAT)
        self.assertNotIn("Authorization", headers)
        self.assertEqual(headers["Accept"], "text/event-stream")
        self.assertEqual(body, dict(CHAT, model="summary-test", stream=True))

    def test_live_deployment_and_same_denials(self):
        for caller, model, code in ((None, "summary", 401), ("demo-elsewhere", "summary", 403),
                                    ("demo-live", "draft", 403)):
            with self.request(caller, model).getresponse() as response:
                self.assertEqual(response.status, code)
        self.assertFalse(self.provider.calls)
        self.provider.first = event({"content": "ok"}, model="summary-live")
        self.provider.rest = event({}, "length", "summary-live") + DONE
        self.provider.release.set()
        with self.request("demo-live").getresponse() as response:
            self.assertEqual(self.read_event(response)["model"], "summary")
            self.assertEqual(self.read_event(response)["choices"][0]["finish_reason"], "length")
            self.assertEqual(response.read(), DONE)
        self.assertEqual(self.provider.calls[0][2]["model"], "summary-live")

    def test_role_only_opening_before_text(self):
        self.provider.first = b": keepalive\n\n" + event({"role": "assistant", "content": None})
        self.provider.rest = event({"content": "80 MiB"}) + LAST + DONE
        with self.request().getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(self.read_event(response), {
                "model": "summary", "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            self.provider.release.set()
            self.assertEqual(self.read_event(response)["choices"][0]["delta"], {"content": "80 MiB"})
            self.assertEqual(self.read_event(response)["choices"][0]["finish_reason"], "stop")
            self.assertEqual(response.read(), DONE)
        self.assertEqual(len(self.provider.calls), 1)

    def test_null_content_requires_exact_opening_shape(self):
        self.provider.release.set()
        self.provider.rest = b""
        opening = {"role": "assistant", "content": None}
        for first in (event({"content": None}), event(dict(opening, role="user")),
                      event(dict(opening, extra=True)), event(opening, "stop"),
                      event(opening, model="other")):
            with self.subTest(first=first):
                self.provider.first = first
                with self.request().getresponse() as response:
                    self.assertEqual(response.status, 502)
                    self.assertEqual(json.loads(response.read()), {"error": {"code": "provider_error"}})

    def test_opening_is_neither_repeatable_nor_a_completion(self):
        self.provider.release.set()
        opening = event({"role": "assistant", "content": None})
        for first, rest in ((FIRST, opening + LAST + DONE), (opening, opening + LAST + DONE),
                            (opening, b""), (opening, DONE)):
            with self.subTest(first=first, rest=rest):
                self.provider.first, self.provider.rest = first, rest
                with self.request().getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(self.read_event(response)["model"], "summary")
                    self.assertEqual(self.read_event(response), {"error": {"code": "provider_error"}})
                    self.assertEqual(response.read(), b"")

    def test_provider_errors_before_stream_are_json(self):
        self.provider.release.set()
        self.provider.rest = b""
        for status, media, first, expected, code in (
                (429, "application/json", b"private", 429, "provider_rate_limited"),
                (503, "application/json", b"private", 502, "provider_error"),
                (200, "text/plain", FIRST, 502, "provider_error"),
                (200, "text/event-stream", event({"content": "x"}, model="other"), 502, "provider_error"),
                (200, "text/event-stream", DONE, 502, "provider_error")):
            self.provider.status, self.provider.media, self.provider.first = status, media, first
            with self.request().getresponse() as response:
                self.assertEqual(response.status, expected)
                self.assertEqual(response.getheader("Content-Type"), "application/json")
                self.assertEqual(json.loads(response.read()), {"error": {"code": code}})

    def test_truncation_or_invalid_delta_after_start_never_signals_success(self):
        self.provider.release.set()
        for rest in (b"", LAST, FIRST + DONE, b"data: private\n\n", LAST + FIRST + DONE,
                     event({"content": 9}), event({"role": "other"})):
            self.provider.rest = rest
            with self.request().getresponse() as response:
                self.assertEqual(self.read_event(response)["model"], "summary")
                if rest == FIRST + DONE:
                    self.read_event(response)
                self.assertEqual(self.read_event(response), {"error": {"code": "provider_error"}})
                self.assertEqual(response.read(), b"")

    def test_client_close_stops_idle_provider(self):
        self.provider.idle = True
        with self.request().getresponse() as response:
            self.assertEqual(self.read_event(response)["model"], "summary")
        self.assertTrue(self.provider.closed.wait(2))
        self.assertEqual(len(self.provider.calls), 1)

    def test_client_close_while_provider_sends_is_quiet(self):
        self.provider.rest = FIRST * 2000 + LAST + DONE
        output = io.StringIO()
        with redirect_stderr(output):
            with self.request().getresponse() as response:
                self.read_event(response)
                self.provider.release.set()
            self.assertTrue(self.gateway.finished.wait(2))
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(len(self.provider.calls), 1)

    def test_half_closed_request_cancels_the_stream(self):
        self.provider.idle = True
        client = self.request()
        with client.sock.dup() as peer, client.getresponse() as response:
            self.read_event(response)
            peer.shutdown(socket.SHUT_WR)
            self.assertTrue(self.provider.closed.wait(2))
            self.assertEqual(response.read(), b"")

    def test_client_close_before_headers_interrupts_wait(self):
        self.provider.before_headers = self.provider.idle = True
        client = self.request()
        self.assertTrue(self.provider.sent.wait(2))
        client.close()
        self.assertTrue(self.provider.closed.wait(2))
        self.assertEqual(len(self.provider.calls), 1)

    def test_timeout_before_first_event(self):
        self.provider.idle = True
        self.provider.first = b""
        self.gateway.io_timeout = 0.3
        with self.request().getresponse() as response:
            self.assertEqual(response.status, 504)
            self.assertEqual(json.loads(response.read()), {"error": {"code": "provider_timeout"}})
        self.assertTrue(self.provider.closed.wait(2))

    def test_deadline_after_stream_starts(self):
        self.provider.idle = True
        with patch.object(stream, "STREAM_SECONDS", 0.35):
            with self.request().getresponse() as response:
                self.assertEqual(self.read_event(response)["model"], "summary")
                self.assertEqual(self.read_event(response), {"error": {"code": "provider_timeout"}})
                self.assertEqual(response.read(), b"")
        self.assertTrue(self.provider.closed.wait(2))

    def test_invalid_choices_and_duplicate_fields(self):
        first = json.loads(FIRST[6:])
        for changes in ({"index": 1}, {"finish_reason": "unknown"}):
            item = dict(first, choices=[dict(first["choices"][0], **changes)])
            with self.assertRaises(ValueError):
                stream.chunk(json.dumps(item).encode(), "summary-test", "summary")
        with self.assertRaises(ValueError):
            stream.chunk(json.dumps(dict(first, choices=first["choices"] * 2)).encode(), "summary-test", "summary")
        with self.assertRaisesRegex(ValueError, "duplicate key"):
            stream.chunk(b'{"model":"a","model":"b"}', "summary-test", "summary")

    def test_bounded_input_and_output(self):
        for raw in (b"x" * (stream.MAX_LINE + 1), b"data: a\ndata: b\n\n", b"invalid\n"):
            with self.assertRaises(ValueError):
                list(stream.events(io.BytesIO(raw)))
        with patch.object(stream, "MAX_STREAM", 16):
            with self.assertRaisesRegex(ValueError, "stream too large"):
                list(stream.events(io.BytesIO(b":x\n\n" * 5)))
        with patch.object(stream, "MAX_STREAM", len(FIRST) + 1):
            with self.assertRaisesRegex(ValueError, "output stream too large"):
                list(stream.frames(io.BytesIO(FIRST), "summary-test", "x" * len(FIRST)))
