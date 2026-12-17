"""Small client for one ordinary chat request to the local model service."""
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import json
import re


MAX_BODY = 256 * 1024
REFUSALS = {
    401: {"unauthenticated"},
    403: {"route_denied"},
    429: {"request_limit", "token_limit", "provider_rate_limited"},
    502: {"provider_error"},
    503: {"identity_unavailable", "provider_unavailable", "quota_unavailable"},
    504: {"provider_timeout"},
}


class ClientError(Exception):
    """Only fixed local messages and recognized gateway codes reach callers."""


@dataclass(frozen=True)
class Completion:
    text: str
    trace_id: str


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ClientError("invalid response")
    return result


def read(response, alias):
    trace, = response.headers.get_all("X-Trace-Id", [])
    length, = response.headers.get_all("Content-Length", [])
    media, = response.headers.get_all("Content-Type", [])
    if (not re.fullmatch("[0-9a-f]{32}", trace) or trace == "0" * 32
            or not re.fullmatch("[0-9]{1,6}", length) or int(length) > MAX_BODY
            or media != "application/json" or "Transfer-Encoding" in response.headers
            or "Content-Encoding" in response.headers):
        raise ClientError("invalid response")
    body = json.loads(response.read().decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(body, dict):
        raise ClientError("invalid response")
    if response.status != 200:
        code = body["error"]["code"]
        if isinstance(code, str) and code in REFUSALS.get(response.status, ()):
            raise ClientError(code)
        raise ClientError("unexpected refusal")
    choice, = body["choices"]
    message = choice["message"]
    content = message["content"]
    if (body["object"] != "chat.completion" or body["model"] != alias
            or type(choice["index"]) is not int or choice["index"] != 0
            or choice["finish_reason"] != "stop" or message["role"] != "assistant"
            or not isinstance(content, str) or not content.strip()):
        raise ClientError("invalid response")
    return Completion(content, trace)


def complete(port, alias, token, system, question):
    """Return one complete response. Never replay a possibly charged request."""
    if (type(port) is not int or not 1 <= port <= 65535
            or not isinstance(alias, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", alias)
            or not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,16384}", token)
            or not all(isinstance(s, str) and len(s) <= MAX_BODY and s.strip() for s in (system, question))):
        raise ClientError("check port, alias, workload token and messages")
    data = {"model": alias, "stream": False, "messages": [
        {"role": "system", "content": system}, {"role": "user", "content": question}]}
    try:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    except UnicodeError:
        raise ClientError("invalid message") from None
    if len(payload) > MAX_BODY:
        raise ClientError("request too large")
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as client:
            client.request("POST", "/v1/chat/completions", payload,
                           {"Content-Type": "application/json", "Authorization": "Bearer " + token})
            with client.getresponse() as response:
                return read(response, alias)
    except (OSError, HTTPException):
        raise ClientError("model service unavailable") from None
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ClientError("invalid response") from None
