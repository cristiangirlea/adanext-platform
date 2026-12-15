"""Exercise an authenticated model route on loopback with an operator-supplied verifier."""
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import time

from platformctl.common import Invalid
from platformctl.registry import identifier
from .model_quota import ValkeyQuota
from .model_trace import Trace


LOOPBACK = "127.0.0.1"
CHAT = "/v1/chat/completions"
MAX_BODY = 256 * 1024
IO_TIMEOUT = 5.0
CLOSE_GRACE = 0.2


@dataclass(frozen=True)
class Scope:
    """The verifier supplies this binding independently of the request body."""
    company: str
    application: str
    environment: str


class ScopeDenied(Exception):
    """The authenticated caller has no matching application binding."""


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def decode(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    if not isinstance(obj, dict):
        raise ValueError("expected an object")
    return obj


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")


def text(value):
    return isinstance(value, str) and bool(value.strip())


def parse_chat(raw):
    obj = decode(raw)
    if set(obj) - {"model", "messages", "stream"} or type(obj.get("stream", False)) is not bool:
        raise ValueError("expected chat messages and an optional boolean stream flag")
    messages = obj.get("messages")
    if not text(obj.get("model")) or not isinstance(messages, list) or not messages:
        raise ValueError("expected a model and messages")
    try:
        identifier(obj["model"], "model")
    except Invalid:
        raise ValueError("invalid model alias") from None
    for item in messages:
        if (not isinstance(item, dict) or set(item) != {"role", "content"}
                or item["role"] not in ("system", "user", "assistant") or not text(item["content"])):
            raise ValueError("expected text messages")
    return obj["model"], messages, obj.get("stream", False)


def completion(raw, deployment, alias):
    obj = decode(raw)
    choices = obj.get("choices")
    if obj.get("model") != deployment or not isinstance(choices, list) or len(choices) != 1:
        raise ValueError("unexpected provider result")
    choice = choices[0]
    if not isinstance(choice, dict) or choice.get("finish_reason") not in ("stop", "length"):
        raise ValueError("expected a completed choice")
    message = choice.get("message")
    if (not isinstance(message, dict) or message.get("role") != "assistant"
            or not text(message.get("content"))):
        raise ValueError("expected an assistant reply")
    return {"object": "chat.completion", "model": alias, "choices": [
        {"index": 0, "finish_reason": choice["finish_reason"],
         "message": {"role": "assistant", "content": message["content"]}}]}


class LocalRoute(ThreadingHTTPServer):
    """No default credentials or deployment. Only operator-configured loopback ports."""

    def __init__(self, registry, authenticate, providers, *, timeout=IO_TIMEOUT, quota=None, sink=None):
        if not callable(authenticate):
            raise ValueError("a verifier is required")
        if not isinstance(providers, Mapping):
            raise ValueError("expected a provider mapping")
        ports = dict(providers)
        if any(type(port) is not int or not 1 <= port <= 65535 for port in ports.values()):
            raise ValueError("expected local provider ports")
        if type(timeout) not in (int, float) or not 0 < timeout <= 300:
            raise ValueError("expected an I/O timeout in (0, 300] seconds")
        if quota is not None and not isinstance(quota, ValkeyQuota):
            raise ValueError("expected a Valkey quota adapter")
        if sink is not None and not callable(sink):
            raise ValueError("expected a local event sink")
        self.sink = sink
        self.quota = quota
        self.registry = registry
        self.authenticate = authenticate
        self.providers = ports
        self.io_timeout = timeout
        super().__init__((LOOPBACK, 0), ChatHandler)


class ChatHandler(BaseHTTPRequestHandler):
    trace = None

    def setup(self):
        super().setup()
        self.connection.settimeout(self.server.io_timeout)

    def handle(self):
        try:
            super().handle()
            if getattr(self, "unread_upload", False):
                self.finish_upload()
        except ConnectionError:
            # There is no client left to receive a response.
            return

    def finish_upload(self):
        # Closing with unread bytes can reset the socket before a client sees an early refusal.
        # Finish sending first, then discard a bounded amount already on its way.
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            # The client may already have closed the connection.
            return
        deadline = time.monotonic() + CLOSE_GRACE
        remaining = MAX_BODY + 1
        while remaining:
            wait = deadline - time.monotonic()
            if wait <= 0:
                return
            self.connection.settimeout(wait)
            try:
                chunk = self.rfile.read1(min(remaining, 16384))
            except TimeoutError:
                return
            if not chunk:
                return
            remaining -= len(chunk)

    def log_message(self, *args):
        # Even the base handler's request line and parsing errors can contain private text.
        pass

    def send_error(self, code, message=None, explain=None):
        self.fail(code, "invalid_http")

    def fail(self, status, code):
        self.reply(status, encode({"error": {"code": code}}), code)

    def begin_reply(self, status, media, size=None):
        self.close_connection = True
        self.send_response(status)
        if self.trace is not None:
            self.send_header("X-Trace-Id", self.trace.trace_id)
        self.send_header("Content-Type", media)
        self.send_header("Cache-Control", "no-store")
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.send_header("Connection", "close")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if self.trace is not None:
            self.trace.status = status

    def reply(self, status, body, outcome):
        self.begin_reply(status, "application/json", len(body))
        if self.command != "HEAD":
            self.wfile.write(body)
        if self.trace is not None:
            self.trace.outcome = outcome

    def do_POST(self):
        self.trace = Trace()
        try:
            self.chat()
        except OSError:
            self.trace.outcome = "client_disconnected"
            self.close_connection = True
        finally:
            self.trace.finish(self.server.sink)

    def chat(self):
        self.unread_upload = True
        if self.path != CHAT:
            return self.fail(404, "unknown_route")
        credentials = self.headers.get_all("Authorization", [])
        if len(credentials) != 1 or not re.fullmatch(r"Bearer [!-~]+", credentials[0], re.IGNORECASE):
            return self.fail(401, "unauthenticated")
        try:
            scope = self.server.authenticate(credentials[0].split(" ", 1)[1])
        except ScopeDenied:
            return self.fail(403, "route_denied")
        except Exception:
            return self.fail(503, "identity_unavailable")
        if not isinstance(scope, Scope):
            return self.fail(401, "unauthenticated")
        if (len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json" or "Content-Encoding" in self.headers):
            return self.fail(415, "expected_json")
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not re.fullmatch("[0-9]{1,10}", lengths[0])):
            return self.fail(400, "invalid_length")
        size = int(lengths[0])
        if size > MAX_BODY:
            return self.fail(413, "request_too_large")
        try:
            raw = self.rfile.read(size)
            self.unread_upload = False
            if len(raw) != size:
                return self.fail(400, "incomplete_request")
            alias, messages, streaming = parse_chat(raw)
            route = self.server.registry.resolve(scope.company, scope.application, scope.environment, alias)
            self.trace.resolved(route)
            payload = {"model": route["deployment"], "messages": messages, "stream": streaming}
            quota = self.server.quota
            if quota is not None:
                payload["max_tokens"] = quota.output_tokens
            request = encode(payload)
        except TimeoutError:
            # A timed-out buffered reader cannot be read again.
            self.unread_upload = False
            return self.fail(408, "request_timeout")
        except (ValueError, RecursionError):
            return self.fail(400, "invalid_chat")
        except Invalid:
            return self.fail(403, "route_denied")
        port = self.server.providers.get(route["provider"])
        if port is None:
            return self.fail(503, "provider_unavailable")
        if len(request) > MAX_BODY:
            return self.fail(413, "request_too_large")
        if quota is not None:
            try:
                refusal = quota.admit(route, messages)
            except Exception:
                return self.fail(503, "quota_unavailable")
            if refusal is not None:
                return self.fail(429, refusal)
        if streaming:
            from .model_stream import serve_stream
            return serve_stream(self, port, request, route["deployment"], alias)
        status, result = self.forward(port, request, route["deployment"], alias)
        if status != 200:
            return self.fail(status, result)
        self.reply(200, result, "completed")

    def forward(self, port, request, deployment, alias):
        try:
            with closing(HTTPConnection(LOOPBACK, port, timeout=self.server.io_timeout)) as upstream:
                upstream.request("POST", CHAT, request, self.trace.provider_headers())
                with upstream.getresponse() as response:
                    if response.status == 429:
                        return 429, "provider_rate_limited"
                    if response.status != 200 or response.headers.get_content_type() != "application/json":
                        raise ValueError("unexpected provider status or type")
                    if response.length is not None and response.length > MAX_BODY:
                        raise ValueError("provider response too large")
                    raw = response.read(MAX_BODY + 1)
                    if len(raw) > MAX_BODY or response.length:
                        raise ValueError("unexpected response size")
                    body = encode(completion(raw, deployment, alias))
                    if len(body) > MAX_BODY:
                        raise ValueError("reply too large")
        except TimeoutError:
            return 504, "provider_timeout"
        except (HTTPException, OSError, ValueError, RecursionError):
            return 502, "provider_error"
        return 200, body
