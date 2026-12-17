"""One model quota reservation per mutually authenticated Valkey connection."""
from ipaddress import ip_address
import re
import socket
import ssl
import time

from .model_quota import RESERVE, WINDOW_SECONDS, count


DEFAULT_TIMEOUT = 5.0
REPLIES = {b":0\r\n": 0, b":1\r\n": 1, b":2\r\n": 2}


def reservation(script, numkeys, key, requests, tokens, cost, seconds):
    """Encode only the fixed reservation as a RESP array of bulk strings."""
    if (script != RESERVE or count(numkeys) != 1 or count(seconds) != WINDOW_SECONDS
            or not isinstance(key, str) or not re.fullmatch(r"model-quota:v1:[0-9a-f]{64}", key)):
        raise ValueError("expected a model quota reservation")
    return _command(("EVAL", RESERVE, 1, key, count(requests), count(tokens), count(cost), WINDOW_SECONDS))


def _command(parts):
    result = bytearray(f"*{len(parts)}\r\n", "ascii")
    for value in parts:
        data = str(value).encode("ascii")
        result.extend(b"$%d\r\n%s\r\n" % (len(data), data))
    return result


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("quota deadline expired")
    return seconds


class QuotaStore:
    """Supply this evaluator to ValkeyQuota. A lost reply never causes a second write."""

    def __init__(self, *, address, port, server_name, ca_file, cert_file, key_file, timeout=DEFAULT_TIMEOUT):
        if not isinstance(address, str) or "%" in address:
            raise ValueError("expected an IP address")
        host = ip_address(address)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("expected a store port")
        if (not isinstance(server_name, str) or not 1 <= len(server_name) <= 253
                or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                           for label in server_name.split("."))):
            raise ValueError("expected a store host name")
        if type(timeout) not in (int, float) or not 0 < timeout <= 300:
            raise ValueError("expected a quota timeout in (0, 300] seconds")
        self.family = socket.AF_INET if host.version == 4 else socket.AF_INET6
        self.endpoint = (str(host), port)
        self.server_name = server_name
        self.timeout = timeout
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.hostname_checks_common_name = False
        self.context.load_verify_locations(cafile=ca_file)
        self.context.load_cert_chain(cert_file, key_file, password=lambda: b"")

    def __call__(self, script, numkeys, key, requests, tokens, cost, seconds):
        payload = reservation(script, numkeys, key, requests, tokens, cost, seconds)
        return self._exchange(payload, REPLIES)

    def ping(self):
        """Check store reachability without touching any registration."""
        self._exchange(b"*1\r\n$4\r\nPING\r\n", {b"+PONG\r\n": None})

    def _exchange(self, payload, replies, *, timeout=None):
        limit = max(map(len, replies))
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        with socket.socket(self.family, socket.SOCK_STREAM) as raw:
            raw.settimeout(remaining(deadline))
            raw.connect(self.endpoint)
            raw.settimeout(remaining(deadline))
            with self.context.wrap_socket(raw, server_hostname=self.server_name) as conn:
                conn.settimeout(remaining(deadline))
                conn.sendall(payload)
                reply = b""
                while reply not in replies:
                    conn.settimeout(remaining(deadline))
                    part = conn.recv(limit - len(reply))
                    reply += part
                    if not part or not any(value.startswith(reply) for value in replies):
                        raise ValueError("invalid quota reply")
                remaining(deadline)
                return replies[reply]
