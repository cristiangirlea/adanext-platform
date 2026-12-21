"""Callers, a tool server and the decision service, inside gateway_check.py's network."""
from contextlib import closing
import io
import json
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

sys.path.insert(0, "/fixture")
import access  # noqa: E402
import workstation_probe as rpc  # noqa: E402

ENDPOINT = urlsplit("http://127.0.0.1:18080/inventory/mcp")
RULES = """
[[rule]]
server = "inventory"
tool = "lookup"
group = "/north/sales"
effect = "allow"
[[rule]]
server = "inventory"
tool = "lookup"
group = "/north/sales/visitors"
effect = "deny"
"""
passed, failed = 0, []
asked = []
reached = []
# Permitted calls on record when a call was sent, and whether the file held one more when it arrived.
before, recorded = [], []


def permitted():
    return sum(json.loads(line)["decision"] == "allowed"
               for path in access.trail.files("/work/audit") for line in path.read_bytes().splitlines())


def expect(name, condition):
    global passed
    if condition:
        passed += 1
    else:
        failed.append(name)


class Tools(rpc.Inventory):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        method = json.loads(raw)["method"]
        reached.append(method)
        if method == "tools/call":
            recorded.append(permitted() > before[-1])
        self.rfile = io.BytesIO(raw)
        super().do_POST()


class FakeRealm:
    def members(self, last=None):
        return {"u-allowed": access.Member("north", frozenset({("north", "sales", "emea")})),
                "u-denied": access.Member("north", frozenset({("north", "sales", "visitors"),
                                                             ("north", "sales", "emea")}))}


class Recorder(access.Handler):
    links = []

    def setup(self):
        super().setup()
        self.links.append(self.connection)

    def do_POST(self):
        asked.append({k.lower() for k in self.headers})
        super().do_POST()


WRONG = {"garbage": b"nonsense", "empty": b"{}", "null": b'{"tools":null}', "none": b"", "list": b'["lookup"]',
         "map": b'{"tools":{"lookup":true}}', "text": b'{"tools":"lookup"}', "number": b'{"tools":1}',
         "mixed": b'{"tools":["lookup",1]}', "mixed first": b'{"tools":[1,"lookup"]}',
         "nested": b'{"tools":[["lookup"]]}', "nulls": b'{"tools":[null,"lookup"]}'}


class Watched(ThreadingHTTPServer):
    """A handler that fails fails the check: a dropped answer would look like a correct refusal. Closing
    waits for the handlers, so a late failure is still reported."""
    daemon_threads = False

    def handle_error(self, request, client_address):
        failed.append(f"a fixture handler failed: {sys.exception()!r}")


class Broken(BaseHTTPRequestHandler):
    """A decision service that answers wrongly."""
    how = None
    served = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = json.dumps({"tools": ["lookup"]}).encode()
        status, how = 200, self.how
        if how == "slow":
            time.sleep(4)
        elif how == "late":
            time.sleep(1)
        elif how == "error":
            status = 500
        elif how == "refusal":
            status = 503
        else:
            body = WRONG[how]
        try:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.served.append(how)
        except ConnectionError:
            # The gateway gave up on the slow answer.
            if how != "slow":
                raise


def serve(server):
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    return server


def stop(server):
    server.shutdown()
    server.server_close()


def send(client, body, method="POST", path=None, token=True):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + client.secret
    if client.session:
        headers.update({"Mcp-Session-Id": client.session, "MCP-Protocol-Version": rpc.VERSION})
    with closing(HTTPConnection("127.0.0.1", 18080, timeout=15)) as connection:
        connection.request(method, path or client.endpoint.path, body, headers)
        response = connection.getresponse()
        return response.status, response.read(65536).decode()


def message(method, params):
    return json.dumps({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})


CALL = message("tools/call", {"name": "lookup", "arguments": {"item": "blue"}})
LIST = message("tools/list", {})


def listed(text):
    """The tools of a complete reply, sent as JSON or as one event."""
    data = [line[5:] for line in text.splitlines() if line.startswith("data:")] or [text]
    return [tool["name"] for tool in json.loads(data[0])["result"]["tools"]]


def ran(client, body=CALL):
    """Whether the tool ran, by what its server saw, and what the caller read."""
    reached.clear()
    before.append(permitted())
    status, text = send(client, body)
    return "tools/call" in reached, status, text


def run(tokens):
    marked = {name: rpc.Client(tokens.pop(name), urlsplit("http://127.0.0.1:18080/marked/mcp"))
              for name in ("allowed fresh", "allowed old", "denied fresh")}
    clients = {name: rpc.Client(token, ENDPOINT) for name, token in tokens.items()}
    access.say = lambda **event: failed.append(f"the service: {event}")
    backend = Watched(("127.0.0.1", 18081), Tools)
    backend.calls, backend.forwarded, backend.instance = [], False, "i"
    serve(backend)
    folder = Path("/work")
    folder.joinpath("rules.toml").write_text(RULES, encoding="utf-8")
    folder.joinpath("suspended.toml").write_text("companies = []\n", encoding="utf-8")
    directory = access.Directory(FakeRealm(), folder, lambda **event: None)
    directory.refresh()
    folder.joinpath("audit").mkdir()
    records = access.trail.Trail("/work/audit", 30, lambda **event: None)
    service = access.Server(("127.0.0.1", 18090), directory, records)
    service.RequestHandlerClass = Recorder
    serve(service)
    end = time.monotonic() + 10
    while 18080 not in rpc.listeners():
        rpc.require(time.monotonic() < end, "listeners")
        time.sleep(0.05)

    status, text = send(clients["allowed"], None, "GET", "/.well-known/oauth-protected-resource/inventory/mcp", False)
    expect("discovery is open without a token", status == 200 and "scopes_supported" in text and not asked)
    status, _ = send(clients["allowed"], LIST, token=False)
    expect("no token is refused before the question", status == 401 and not asked)

    plain = rpc.Client("", urlsplit("http://127.0.0.1:18080/plain/mcp"))
    for client in (*clients.values(), *marked.values(), plain):
        client.initialize()
    expect("the caller's token never reaches the service", asked and all("accept" in h and "authorization" not in h for h in asked))
    ok, status, text = ran(clients["allowed"])
    expect("a permitted call reaches the server", ok and status == 200 and "i:blue" in text)
    expect("a permitted tool is listed", '"lookup"' in send(clients["allowed"], LIST)[1])
    for name in ("denied", "other", "bare"):
        ok, _, text = ran(clients[name])
        expect(f"{name}: the call is stopped", not ok and "i:blue" not in text)
        status, text = send(clients[name], LIST)
        expect(f"{name}: the tool is hidden", status == 200 and '"lookup"' not in text)
    for name, body in {
            "batch": "[" + CALL + "]", "unknown tool": CALL.replace("lookup", "other"),
            "repeated key": CALL.replace('"method": ', '"method": "tools/list", "method": ', 1),
            "large": CALL.replace('"blue"', '"blue", "pad": "' + "x" * 300_000 + '"'),
            "oversized": CALL.replace('"blue"', '"blue", "pad": "' + "x" * 2_200_000 + '"')}.items():
        expect(f"denied caller, {name}: the call is stopped", not ran(clients["denied"], body)[0])
    reached.clear()
    send(clients["denied"], message("resources/read", {"uri": "file:///x"}))
    expect("resources are closed too", not reached)

    for name, client in marked.items():
        expect(f"a tool marked for approval, {name}", ran(client)[0] is (name == "allowed fresh"))

    expect("no arguments or tokens are recorded", not [
        word for path in access.trail.files("/work/audit") for word in ("blue", "eyJ", "Bearer")
        if word in path.read_text()])
    flush = records.sync
    for name, wrong in (("failing", lambda handle: 1 / 0), ("slow", lambda handle: time.sleep(3))):
        records.sync = wrong
        expect(f"a {name} disk stops the call", not ran(clients["allowed"])[0])
    records.sync = flush
    # The slow flush may still be running; the next record waits for it.
    time.sleep(2)
    expect("a working disk lets calls through again", ran(clients["allowed"])[0])

    folder.joinpath("suspended.toml").write_text('companies = ["north"]\n', encoding="utf-8")
    directory.refresh()
    expect("a suspended company is stopped", not ran(clients["allowed"])[0])
    folder.joinpath("suspended.toml").write_text("companies = []\n", encoding="utf-8")
    directory.refresh()
    expect("a restored company calls again", ran(clients["allowed"])[0])
    directory.max_age = -1
    ok, status, text = ran(clients["allowed"])
    expect("a stale directory stops the call", not ok and status == 503 and text == "")
    stop(service)
    # The gateway keeps its connections, and their threads would go on answering for a stopped service.
    for link in Recorder.links:
        try:
            link.shutdown(socket.SHUT_RDWR)
        except OSError:
            # Closed already.
            continue
    expect("a missing service stops the call", not ran(clients["allowed"])[0])
    expect("each call had its record on disk before the server saw it", len(recorded) >= 4 and all(recorded))
    expect("the records form one chain", access.trail.export("/work/audit")[0] == records.number > 0)
    expect("an unprotected server is unchanged", ran(plain)[0])
    for how in (*WRONG, "error", "refusal", "slow"):
        broken = Watched(("127.0.0.1", 18090), Broken)
        Broken.how = how
        serve(broken)
        began = time.monotonic()
        expect(f"{how} answer: the call is stopped", not ran(clients["allowed"])[0])
        expect(f"{how} answer: refused within three seconds", time.monotonic() - began < 3)
        status, text = send(clients["allowed"], LIST)
        expect(f"{how} answer: the tool is hidden", listed(text) == [] if how in WRONG else status >= 400)
        expect(f"{how} answer: it was given", how == "slow" or Broken.served.count(how) >= 2)
        stop(broken)
    broken, Broken.how = Watched(("127.0.0.1", 18090), Broken), "late"
    serve(broken)
    expect("an answer within the gateway's limit still counts", ran(clients["allowed"])[0])
    stop(broken)
    stop(backend)
    return {"passed": passed, "failed": failed}


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin))))
