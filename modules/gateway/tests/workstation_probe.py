"""Synthetic backend and two clients for workstation.py. Run only inside its fixture."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from urllib.parse import urlsplit


HOST = "127.0.0.1"
VERSION = "2025-06-18"
MAX_BODY = 65536
TOOL = {"name": "lookup", "description": "Read the sample inventory.",
        "inputSchema": {"type": "object", "properties": {"item": {"type": "string"}},
                        "required": ["item"], "additionalProperties": False},
        "annotations": {"readOnlyHint": True}}


class Failure(Exception):
    pass


class ProtocolError(Failure):
    def __init__(self, code):
        super().__init__("reply")
        self.code = code


def require(condition, stage):
    if not condition:
        raise Failure(stage)


class Inventory(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(4)

    def parse_request(self):
        if not super().parse_request():
            return False
        if "Authorization" in self.headers:
            self.server.forwarded = True
            self.send_error(400)
            return False
        return True

    def do_GET(self):
        self.send_error(405)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/mcp" or not 0 < size <= MAX_BODY:
            self.send_error(400)
            return
        message = json.loads(self.rfile.read(size))
        method = message["method"]
        if method == "initialize":
            result = {"protocolVersion": VERSION, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "inventory", "version": "1"}}
        elif method == "notifications/initialized":
            self.send_response(202)
            self.end_headers()
            return
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            params = message["params"]
            item = params["arguments"]["item"]
            if params["name"] != TOOL["name"] or item not in ("blue", "green"):
                self.send_error(400)
                return
            self.server.calls.append(item)
            result = {"content": [{"type": "text", "text": self.server.instance + ":" + item}]}
        else:
            self.send_error(400)
            return
        body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def read_reply(reply):
    lengths = reply.headers.get_all("Content-Length", [])
    raw = reply.read(MAX_BODY + 1)
    require(len(raw) <= MAX_BODY, "size")
    if lengths:
        require("Transfer-Encoding" not in reply.headers and lengths == [str(len(raw))], "length")
    return raw


def parse(media, body, request_id):
    require(len(body) <= MAX_BODY, "size")
    text = body.decode("utf-8")
    if media == "text/event-stream":
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        require(text.endswith("\n\n"), "events")
        data = [line[5:].strip() for line in text.split("\n") if line.startswith("data:")]
        require(len(data) == 1, "events")
        text = data[0]
    else:
        require(media == "application/json", "media")
    obj = json.loads(text)
    require(isinstance(obj, dict) and obj.get("jsonrpc") == "2.0" and type(obj.get("id")) is int
            and obj["id"] == request_id, "reply")
    if "error" in obj:
        error = obj["error"]
        require("result" not in obj and isinstance(error, dict) and type(error.get("code")) is int
                and isinstance(error.get("message"), str), "reply")
        raise ProtocolError(error["code"])
    require(isinstance(obj.get("result"), dict), "reply")
    return obj["result"]


class Client:
    def __init__(self, secret, endpoint):
        self.endpoint = endpoint
        self.secret = secret
        self.session = None

    def post(self, method, params, number=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "Authorization": "Bearer " + self.secret}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
            headers["MCP-Protocol-Version"] = VERSION
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if number is not None:
            body["id"] = number
        with closing(HTTPConnection(HOST, self.endpoint.port, timeout=4)) as connection:
            connection.request("POST", self.endpoint.path, json.dumps(body), headers)
            with connection.getresponse() as reply:
                require(reply.status == (202 if number is None else 200), method)
                raw = read_reply(reply)
                if number is None:
                    require(not raw, "notification")
                    return
                result = parse(reply.headers.get_content_type(), raw, number)
                if method == "initialize":
                    sid = reply.headers.get_all("Mcp-Session-Id", [])
                    require(len(sid) == 1 and re.fullmatch(r"[!-~]{1,4096}", sid[0]), "session")
                    self.session = sid[0]
                return result

    def initialize(self):
        reply = self.post("initialize", {"protocolVersion": VERSION, "capabilities": {},
                                         "clientInfo": {"name": "workstation", "version": "1"}}, 1)
        require(reply.get("protocolVersion") == VERSION and
                isinstance(reply.get("capabilities", {}).get("tools"), dict), "initialize")
        self.post("notifications/initialized", {})

    def call(self, item, instance):
        listing = self.post("tools/list", {}, 2)
        # Canonical JSON keeps booleans distinct from the numbers 0 and 1.
        require(json.dumps(listing.get("tools"), sort_keys=True) == json.dumps([TOOL], sort_keys=True)
                and "nextCursor" not in listing, "listing")
        result = self.post("tools/call", {"name": TOOL["name"], "arguments": {"item": item}}, 3)
        require(result.get("isError", False) is False and
                result.get("content") == [{"type": "text", "text": instance + ":" + item}], "content")


def listeners():
    # The fixture has its own Linux network namespace. Only the five test listeners belong here.
    found = set()
    for name in ("tcp", "tcp6"):
        lines = Path("/proc/net", name).read_text(encoding="ascii").splitlines()[1:]
        for line in lines:
            fields = line.split()
            if fields[3] == "0A":
                address, port = fields[1].split(":")
                require(name == "tcp" and address == "0100007F", "binding")
                found.add(int(port, 16))
    return found


def exercise(server, secret, endpoint):
    first, second = Client(secret, endpoint), Client(secret, endpoint)
    first.initialize()
    second.initialize()
    require(first.session != second.session, "distinct")
    first.call("blue", server.instance)
    second.call("green", server.instance)


@contextmanager
def inventory(port, handler=Inventory):
    with ThreadingHTTPServer((HOST, port), handler) as server:
        server.daemon_threads = False
        server.calls = []
        server.forwarded = False
        server.instance = secrets.token_hex(16)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
    # server_close has now joined every handler. The outer container deadline covers shutdown.
    require(not server.forwarded and server.calls == ["blue", "green"], "calls")


def run(secret, profile):
    require(re.fullmatch(r"[a-f0-9]{64}", secret), "fixture")
    require(set(p.name for p in Path("/sys/class/net").iterdir()) == {"lo"}, "network")
    endpoint = urlsplit(profile["client_url"])
    backend = urlsplit(profile["backend_url"])
    expected = {int(address.split(":")[1]) for address in profile["listeners"].values()}
    expected.update((endpoint.port, backend.port))
    require(len(expected) == 5, "listeners")
    with inventory(backend.port) as server:
        end = time.monotonic() + 8
        while listeners() != expected:
            require(time.monotonic() < end, "listeners")
            time.sleep(0.05)
        exercise(server, secret, endpoint)
        require(listeners() == expected, "listeners")


if __name__ == "__main__":
    try:
        require(len(sys.argv) == 2 and sys.argv[0] == "-c", "fixture")
        run(sys.stdin.buffer.read(65).decode("ascii"), json.loads(sys.argv[1]))
    except Exception as error:
        print(str(error) if isinstance(error, Failure) else "fixture")
        sys.exit(1)
    print("passed")
