"""A bounded text-only SSE relay for the local model route."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException
import select
import socket
import threading
import time

from .model_route import CHAT, LOOPBACK, decode, encode


MAX_LINE = 64 * 1024
MAX_STREAM = 4 * 1024 * 1024
STREAM_SECONDS = 120
POLL_SECONDS = 0.05
DONE = b"data: [DONE]\n\n"


@contextmanager
def observe(client, upstream):
    """Interrupt even a blocked provider read on disconnect or an overall timeout."""
    finished = threading.Event()
    expired = threading.Event()
    cancelled = threading.Event()
    deadline = time.monotonic() + STREAM_SECONDS

    def watch(peer):
        try:
            while not finished.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    expired.set()
                    break
                # One request per connection. EOF or further input cancels this call.
                if select.select([client], [], [], min(left, POLL_SECONDS))[0]:
                    cancelled.set()
                    break
        except (OSError, ValueError):
            cancelled.set()
        if not finished.is_set():
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                # The provider may already have closed its side.
                pass

    # HTTPConnection may relinquish its socket to the response on Connection: close.
    with upstream.dup() as peer:
        thread = threading.Thread(target=watch, args=(peer,), daemon=True)
        thread.start()
        try:
            yield expired, cancelled
        finally:
            finished.set()
            thread.join()


def events(response):
    """Accept one data line per event. Bound both individual lines and total input."""
    left = MAX_STREAM
    pending = None
    while left > 0:
        line = response.readline(min(left, MAX_LINE) + 1)
        if not line or len(line) > min(left, MAX_LINE) or not line.endswith(b"\n"):
            raise ValueError("incomplete or oversized event")
        left -= len(line)
        line = line.removesuffix(b"\n").removesuffix(b"\r")
        if not line:
            if pending is not None:
                yield pending
                pending = None
        elif line.startswith(b":"):
            continue
        elif pending is None and line.startswith(b"data:"):
            pending = line[5:].strip()
        else:
            raise ValueError("expected one data field")
    raise ValueError("stream too large")


def chunk(raw, deployment, alias, *, first=False):
    item = decode(raw)
    choices = item.get("choices")
    if item.get("model") != deployment or not isinstance(choices, list) or len(choices) != 1:
        raise ValueError("unexpected stream source")
    choice = choices[0]
    if not isinstance(choice, dict) or type(choice.get("index")) is not int or choice["index"] != 0:
        raise ValueError("expected a single choice")
    delta = choice.get("delta")
    reason = choice.get("finish_reason")
    if first and reason is None and delta == {"role": "assistant", "content": None}:
        delta = {"role": "assistant"}
    if (not isinstance(delta, dict) or set(delta) - {"role", "content"}
            or delta.get("role", "assistant") != "assistant" or reason not in (None, "stop", "length")
            or not isinstance(delta.get("content", ""), str) or not delta and reason is None):
        raise ValueError("expected a text delta")
    data = {"object": "chat.completion.chunk", "model": alias,
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
    return b"data: " + encode(data) + b"\n\n", reason


def frames(response, deployment, alias, trace=None):
    # Hold the last choice until the provider confirms completion.
    final = None
    trailer = False
    left = MAX_STREAM
    for index, raw in enumerate(events(response)):
        if raw == b"[DONE]":
            if final is None:
                raise ValueError("missing final choice")
            yield final + DONE
            return
        if final is not None:
            if trace is None or trace.reserved is None or trailer:
                raise ValueError("extra choice after finish")
            item = decode(raw)
            if item.get("model") != deployment or item.get("choices") != [] or "usage" not in item:
                raise ValueError("expected a final usage report")
            trace.usage(item["usage"])
            trailer = True
            continue
        frame, reason = chunk(raw, deployment, alias, first=index == 0)
        left -= len(frame)
        if left < len(DONE):
            raise ValueError("output stream too large")
        if reason is None:
            yield frame
        else:
            final = frame


def serve_stream(handler, port, payload, deployment, alias, before_send=None):
    started = False
    expired = cancelled = None
    try:
        with closing(HTTPConnection(LOOPBACK, port, timeout=handler.server.io_timeout)) as upstream:
            upstream.connect()
            with observe(handler.connection, upstream.sock) as (expired, cancelled):
                headers = handler.trace.provider_headers()
                headers["Accept"] = "text/event-stream"
                if before_send is not None:
                    before_send()
                upstream.request("POST", CHAT, payload, headers)
                with upstream.getresponse() as response:
                    if response.status == 429:
                        try:
                            return handler.fail(429, "provider_rate_limited")
                        except OSError:
                            handler.trace.outcome = "client_disconnected"
                            return
                    if response.status != 200 or response.headers.get_content_type() != "text/event-stream":
                        raise ValueError("unexpected provider response")
                    for frame in frames(response, deployment, alias, handler.trace):
                        if cancelled.is_set():
                            handler.trace.outcome = "client_disconnected"
                            return
                        if expired.is_set():
                            raise TimeoutError
                        try:
                            if not started:
                                handler.begin_reply(200, "text/event-stream")
                                started = True
                            handler.wfile.write(frame)
                        except OSError:
                            handler.trace.outcome = "client_disconnected"
                            return
                    if not started:
                        raise ValueError("empty stream")
                    handler.trace.outcome = "completed"
                    return
    except TimeoutError:
        timed_out = True
    except (HTTPException, OSError, ValueError, RecursionError):
        timed_out = expired is not None and expired.is_set()
    # Cleanup can fail after a terminal response. Do not send a second result.
    if handler.trace.outcome is not None:
        return
    if cancelled is not None and cancelled.is_set():
        handler.trace.outcome = "client_disconnected"
        return
    code = "provider_timeout" if timed_out else "provider_error"
    try:
        if not started:
            return handler.fail(504 if timed_out else 502, code)
        handler.wfile.write(b"data: " + encode({"error": {"code": code}}) + b"\n\n")
        handler.trace.outcome = code
    except OSError:
        handler.trace.outcome = "client_disconnected"
