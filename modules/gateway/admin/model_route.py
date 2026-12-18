"""Exercise an authenticated model route on loopback with an operator-supplied verifier."""
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from functools import partial
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import select
import socket
import time

from platformctl.common import Invalid
from platformctl.registry import identifier
from .model_admission import Admission, AdmissionError, Cancelled, QueueFull, WaitExpired
from .model_quota import ValkeyQuota
from .model_trace import Trace


LOOPBACK = "127.0.0.1"
CHAT = "/v1/chat/completions"
MAX_BODY = 256 * 1024
MAX_COUNT_BODY = 8192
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


@dataclass(frozen=True)
class LlamaCppCounter:
    """Use one verified loopback deployment's chat template and tokenizer."""
    provider: str
    deployment: str
    port: int
    timeout: float = IO_TIMEOUT

    def __post_init__(self):
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("expected a local provider port")
        if type(self.timeout) not in (int, float) or not 0 < self.timeout <= 300:
            raise ValueError("expected an I/O timeout in (0, 300] seconds")

    def __call__(self, provider, deployment, messages, *, before_send=None):
        if (provider, deployment) != (self.provider, self.deployment):
            raise ValueError("unconfigured token counter")
        body = encode({"model": deployment, "messages": messages})
        with closing(HTTPConnection(LOOPBACK, self.port, timeout=self.timeout)) as upstream:
            if before_send is not None:
                upstream.connect()
                before_send()
            upstream.request("POST", "/v1/messages/count_tokens", body, {"Content-Type": "application/json"})
            with upstream.getresponse() as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise ValueError("count unavailable")
                raw = response.read(MAX_COUNT_BODY + 1)
                if len(raw) > MAX_COUNT_BODY or response.length:
                    raise ValueError("unexpected count response size")
                result = decode(raw)
                if set(result) != {"input_tokens"}:
                    raise ValueError("unexpected count result")
                return result["input_tokens"]


def completion(obj, deployment, alias):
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

    def __init__(self, registry, authenticate, providers, *, timeout=IO_TIMEOUT, quota=None, sink=None, port=0,
                 admission=None):
        if admission is not None and not isinstance(admission, Admission):
            raise ValueError("expected shared provider admission")
        self.admission = admission
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("expected a loopback listener port")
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
        super().__init__((LOOPBACK, port), ChatHandler)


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
            measured = quota is not None and isinstance(quota.count_input, LlamaCppCounter)
            if quota is not None:
                payload["max_tokens"] = quota.output_tokens
                if measured and streaming:
                    payload["stream_options"] = {"include_usage": True}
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
        if measured and quota.count_input.port != port:
            return self.fail(503, "quota_unavailable")
        admission = self.server.admission
        if admission is None:
            return self.dispatch(route, messages, streaming, request, port, measured)
        start = time.monotonic()
        try:
            try:
                grant = admission.grant(route, self.disconnected)
            except AdmissionError as error:
                self.trace.admission_lost = error.cleanup_uncertain
                raise
            finally:
                self.trace.admission_wait_ms = int((time.monotonic() - start) * 1000)
            try:
                with grant:
                    # The token or the signing snapshot may have expired while waiting.
                    try:
                        current = self.server.authenticate(credentials[0].split(" ", 1)[1])
                    except ScopeDenied:
                        return self.fail(403, "route_denied")
                    except Exception:
                        return self.fail(503, "identity_unavailable")
                    if not isinstance(current, Scope):
                        return self.fail(401, "unauthenticated")
                    if current != scope:
                        return self.fail(403, "route_denied")
                    return self.dispatch(route, messages, streaming, request, port, measured, grant)
            finally:
                self.trace.admission_lost = grant.lost.is_set()
        except Cancelled:
            self.close_connection = True
            self.trace.outcome = "client_disconnected"
        except QueueFull:
            self.fail(429, "admission_full")
        except WaitExpired:
            self.fail(503, "admission_timeout")
        except AdmissionError:
            self.fail(503, "admission_unavailable")

    def disconnected(self):
        # This connection accepts a single request. EOF or further input ends the wait.
        try:
            return bool(select.select([self.connection], [], [], 0)[0])
        except (OSError, ValueError):
            return True

    def dispatch(self, route, messages, streaming, request, port, measured, grant=None):
        def check():
            if self.disconnected():
                raise Cancelled
            grant.check()

        quota = self.server.quota
        alias = route["alias"]
        if grant is not None:
            check()
        if quota is not None:
            try:
                if grant is not None:
                    if measured:
                        # Bind the guard to this request only. Other handlers share the adapter.
                        quota = replace(quota, count_input=partial(quota.count_input, before_send=check))
                    refusal, inputs = quota.reserve(route, messages, before_reserve=check)
                elif measured:
                    refusal, inputs = quota.reserve(route, messages)
                else:
                    refusal = quota.admit(route, messages)
            except AdmissionError:
                if grant is not None:
                    raise
                return self.fail(503, "quota_unavailable")
            except Exception:
                return self.fail(503, "quota_unavailable")
            if refusal is not None:
                return self.fail(429, refusal)
            if measured:
                self.trace.reserved = {"input_tokens": inputs, "output_tokens": quota.output_tokens}
        if grant is not None:
            check()
        before_send = check if grant is not None else None
        if streaming:
            from .model_stream import serve_stream
            return serve_stream(self, port, request, route["deployment"], alias, before_send)
        status, result = self.forward(port, request, route["deployment"], alias, before_send)
        if status != 200:
            return self.fail(status, result)
        self.reply(200, result, "completed")

    def forward(self, port, request, deployment, alias, before_send=None):
        try:
            with closing(HTTPConnection(LOOPBACK, port, timeout=self.server.io_timeout)) as upstream:
                headers = self.trace.provider_headers()
                if before_send is not None:
                    upstream.connect()
                    before_send()
                upstream.request("POST", CHAT, request, headers)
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
                    obj = decode(raw)
                    body = encode(completion(obj, deployment, alias))
                    self.trace.usage(obj.get("usage"))
                    if len(body) > MAX_BODY:
                        raise ValueError("reply too large")
        except TimeoutError:
            return 504, "provider_timeout"
        except (HTTPException, OSError, ValueError, RecursionError):
            return 502, "provider_error"
        return 200, body
