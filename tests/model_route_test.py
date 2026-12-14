"""Run the gateway contract and a synthetic chat provider on separate loopback ports."""
from contextlib import closing, contextmanager, redirect_stderr
from http.client import HTTPConnection, HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import threading
import unittest

from modules.gateway.admin import model_route as route
from platformctl.common import load_toml
from platformctl.registry import Registry
from support import ROOT


CHAT = {"model": "summary", "messages": [{"role": "user", "content": "Synthetic note λ"}]}
SCOPES = {
    "demo-test": route.Scope("acme", "notes", "test"),
    "demo-live": route.Scope("acme", "notes", "live"),
    "demo-elsewhere": route.Scope("elsewhere", "notes", "test"),
    "demo-other": route.Scope("acme", "other", "test"),
}


@contextmanager
def serving(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers, data))
        if self.server.delay:
            self.server.release.wait(3)
            return
        body = self.server.body
        if body is None:
            body = json.dumps({
                "model": data["model"], "private_field": "provider-only",
                "choices": [{"finish_reason": "stop",
                             "message": {"role": "assistant", "content": "Answered λ"}}],
            }).encode()
        self.send_response(self.server.code)
        self.send_header("Content-Type", self.server.media)
        self.send_header("Content-Length", str(len(body) + self.server.extra))
        self.end_headers()
        self.wfile.write(body)


class ModelRouteTest(unittest.TestCase):
    def setUp(self):
        self.data = load_toml(Path(ROOT, "config", "registry.example.toml"))
        self.book = Registry(self.data)
        self.provider = self.local_provider()
        self.ports = {"fixture": self.provider.server_port}
        self.gateway = self.enterContext(serving(route.LocalRoute(self.book, SCOPES.get, self.ports)))

    def local_provider(self):
        provider = ThreadingHTTPServer((route.LOOPBACK, 0), Provider)
        provider.calls = []
        provider.code = 200
        provider.body = None
        provider.media = "application/json"
        provider.extra = 0
        provider.delay = False
        provider.release = threading.Event()
        self.enterContext(serving(provider))
        self.addCleanup(provider.release.set)
        return provider

    def post(self, data=CHAT, *, caller="demo-test", path=route.CHAT, media="application/json"):
        headers = {"Content-Type": media, "X-Local-Note": "client-only"}
        if caller:
            headers["Authorization"] = "Bearer " + caller
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        with closing(HTTPConnection(route.LOOPBACK, self.gateway.server_port, timeout=4)) as client:
            client.request("POST", path, body, headers)
            with client.getresponse() as reply:
                self.assertEqual(reply.getheader("Cache-Control"), "no-store")
                if reply.status == 401:
                    self.assertEqual(reply.getheader("WWW-Authenticate"), "Bearer")
                return reply.status, json.loads(reply.read())

    def denied(self, status, code, *args, **kwargs):
        self.assertEqual(self.post(*args, **kwargs), (status, {"error": {"code": code}}))

    def test_exact_provider_and_alias_for_each_verified_scope(self):
        for caller, model, target in (("demo-test", "summary", "summary-test"),
                                      ("demo-live", "summary", "summary-live"),
                                      ("demo-test", "draft", "draft-test")):
            status, result = self.post(dict(CHAT, model=model, stream=False), caller=caller)
            self.assertEqual(status, 200)
            self.assertEqual(result, {"model": model, "object": "chat.completion", "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Answered λ"}}]})
            path, headers, body = self.provider.calls[-1]
            self.assertEqual(path, "/v1/chat/completions")
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("X-Local-Note", headers)
            self.assertEqual(body, dict(CHAT, model=target, stream=False))
        self.assertEqual(len(self.provider.calls), 3)

    def test_provider_is_selected_by_registration(self):
        alternate = self.local_provider()
        live = next(row for row in self.data["application"] if row["environment"] == "live")
        live["routes"]["summary"]["provider"] = "alternate"
        self.gateway.registry = Registry(self.data)
        self.gateway.providers["alternate"] = alternate.server_port
        self.assertEqual(self.post(caller="demo-live")[0], 200)
        self.assertEqual(self.post(caller="demo-test")[0], 200)
        self.assertEqual([body["model"] for _, _, body in alternate.calls], ["summary-live"])
        self.assertEqual([body["model"] for _, _, body in self.provider.calls], ["summary-test"])

    def test_rejections_before_provider(self):
        self.denied(404, "unknown_route", path="/mcp")
        for caller in (None, "demo-absent"):
            self.denied(401, "unauthenticated", caller=caller)
        for caller in ("demo-elsewhere", "demo-other"):
            self.denied(403, "route_denied", caller=caller)
        self.denied(403, "route_denied", dict(CHAT, model="draft"), caller="demo-live")
        self.denied(403, "route_denied", dict(CHAT, model="missing"))
        self.gateway.providers = {}
        self.denied(503, "provider_unavailable")
        self.assertFalse(self.provider.calls)

    def test_bad_requests(self):
        self.denied(415, "expected_json", media="text/plain")
        self.denied(413, "request_too_large", b" " * (route.MAX_BODY + 1))
        for value in (b"{", b"\xff", b'{"model":"summary","model":"draft"}', [],
                      {}, dict(CHAT, company="acme"), dict(CHAT, environment="test"),
                      dict(CHAT, stream="true"), dict(CHAT, stream=0), dict(CHAT, model=5),
                      dict(CHAT, model="two words"),
                      dict(CHAT, messages=[]), dict(CHAT, messages=["note"]),
                      dict(CHAT, messages=[{"role": "user", "content": ""}]),
                      dict(CHAT, messages=[{"role": "tool", "content": "unknown"}])):
            with self.subTest(value=value):
                self.denied(400, "invalid_chat", value)
        self.assertFalse(self.provider.calls)

    def test_unsupported_methods_have_generic_errors(self):
        for method in ("GET", "HEAD"):
            with closing(HTTPConnection(route.LOOPBACK, self.gateway.server_port, timeout=4)) as client:
                client.request(method, route.CHAT)
                with client.getresponse() as reply:
                    self.assertEqual(reply.status, 501)
                    body = reply.read()
                    if method == "HEAD":
                        self.assertEqual(body, b"")
                    else:
                        self.assertEqual(json.loads(body), {"error": {"code": "invalid_http"}})
        self.assertFalse(self.provider.calls)

    def test_header_and_body_validation_before_dispatch(self):
        # Feed parsed metadata to the handler directly, without opening a client connection.
        headers = {"Authorization": "Bearer demo-test", "Content-Type": "application/json",
                   "Content-Length": "50"}
        for field, values, status, code in (
                ("Authorization", ["other"], 401, "unauthenticated"),
                ("Authorization", ["Bearer demo-test"] * 2, 401, "unauthenticated"),
                ("Content-Type", ["application/json"] * 2, 415, "expected_json"),
                ("Content-Encoding", ["gzip"], 415, "expected_json"),
                ("Transfer-Encoding", ["chunked"], 400, "invalid_length"),
                ("Content-Length", [], 400, "invalid_length"),
                ("Content-Length", ["50", "50"], 400, "invalid_length"),
                ("Content-Length", ["unknown"], 400, "invalid_length"),
                ("Content-Length", ["50"], 400, "incomplete_request")):
            with self.subTest(field=field, values=values):
                handler = object.__new__(route.ChatHandler)
                handler.path = route.CHAT
                handler.command = "POST"
                handler.request_version = "HTTP/1.1"
                handler.requestline = f"POST {route.CHAT} HTTP/1.1"
                handler.headers = HTTPMessage()
                handler.server = self.gateway
                handler.rfile = io.BytesIO(b"{}")
                handler.wfile = io.BytesIO()
                for key, value in headers.items():
                    if key != field:
                        handler.headers[key] = value
                for value in values:
                    handler.headers[field] = value
                handler.do_POST()
                head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
                self.assertEqual(int(head.split()[1]), status)
                self.assertEqual(json.loads(body), {"error": {"code": code}})
        self.assertFalse(self.provider.calls)

    def test_client_upload_errors_over_http(self):
        headers = {"Authorization": "Bearer demo-test", "Content-Type": "application/json"}
        with closing(HTTPConnection(route.LOOPBACK, self.gateway.server_port, timeout=4)) as client:
            client.request("POST", route.CHAT, iter([json.dumps(CHAT).encode()]), headers, encode_chunked=True)
            with client.getresponse() as reply:
                self.assertEqual(reply.status, 400)
                self.assertEqual(json.loads(reply.read()), {"error": {"code": "invalid_length"}})

        # A client that pauses before sending its text should get the configured read timeout.
        with serving(route.LocalRoute(self.book, SCOPES.get, self.ports, timeout=0.25)) as local:
            with closing(HTTPConnection(route.LOOPBACK, local.server_port, timeout=3)) as client:
                client.putrequest("POST", route.CHAT)
                for key, value in headers.items():
                    client.putheader(key, value)
                client.putheader("Content-Length", str(len(json.dumps(CHAT).encode())))
                client.endheaders()
                with client.getresponse() as reply:
                    self.assertEqual(reply.status, 408)
                    self.assertEqual(json.loads(reply.read()), {"error": {"code": "request_timeout"}})
        self.assertFalse(self.provider.calls)

    def test_failed_identity_lookup_and_private_diagnostics(self):
        def unavailable(_):
            raise RuntimeError("private diagnostic")

        output = io.StringIO()
        with redirect_stderr(output):
            self.post()
            self.gateway.authenticate = unavailable
            self.denied(503, "identity_unavailable")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(output.getvalue(), "")

    def test_throttling_and_other_failures_never_replay_or_relay_diagnostics(self):
        self.provider.body = b"private provider diagnostic"
        self.provider.code = 429
        self.denied(429, "provider_rate_limited")
        self.provider.code = 503
        self.denied(502, "provider_error")
        self.assertEqual(len(self.provider.calls), 2)

    def test_invalid_provider_replies(self):
        valid_message = {"role": "assistant", "content": "ok"}
        choice = {"message": valid_message, "finish_reason": "stop"}
        for model, choices in (("different", [choice]), ("summary-test", []),
                               ("summary-test", [None]), ("summary-test", [choice, choice]),
                               ("summary-test", [dict(choice, message={})])):
            self.provider.body = json.dumps({"model": model, "choices": choices}).encode()
            self.denied(502, "provider_error")
        for body in (b"{}", b"invalid json", b" " * (route.MAX_BODY + 1)):
            self.provider.body = body
            self.denied(502, "provider_error")
        self.provider.body = None
        self.provider.extra = 1
        self.denied(502, "provider_error")
        self.provider.extra = 0
        self.provider.media = "text/plain"
        self.denied(502, "provider_error")

    def test_provider_timeout(self):
        self.provider.delay = True
        self.gateway.io_timeout = 0.25
        self.denied(504, "provider_timeout")
        self.assertEqual(len(self.provider.calls), 1)

    def test_no_default_verifier_or_remote_destinations(self):
        with self.assertRaisesRegex(ValueError, "mapping"):
            route.LocalRoute(self.book, SCOPES.get, None)
        with self.assertRaisesRegex(ValueError, "verifier"):
            route.LocalRoute(self.book, None, self.ports)
        for port in (0, True, 65536, "provider.example.invalid"):
            with self.assertRaisesRegex(ValueError, "ports"):
                route.LocalRoute(self.book, SCOPES.get, {"fixture": port})
        for timeout in (0, True, float("nan"), 301):
            with self.assertRaisesRegex(ValueError, "timeout"):
                route.LocalRoute(self.book, SCOPES.get, self.ports, timeout=timeout)
