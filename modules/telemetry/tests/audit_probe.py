"""Synthetic collector receiver and tool calls inside the disposable network."""
import io
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
import threading
import time
from urllib.parse import urlsplit


def check_protocol(client, rpc):
    try:
        client.post("tools/call", {"name": "lookup", "arguments": {"item": "sample-argument"}}, 4)
    except rpc.ProtocolError as error:
        rpc.require(error.code == -32602, "protocol")
    else:
        raise rpc.Failure("protocol")


def run():
    sys.path.insert(0, "/fixture")
    import workstation_probe
    from workstation_probe import Client, Inventory, inventory, listeners, require

    exports = []

    class Receiver(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            pass

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/logs" or not 0 < size <= 262144 or len(exports) >= 8:
                self.send_error(400)
                return
            exports.append(self.rfile.read(size).decode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    class Sample(Inventory):
        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                self.send_error(400)
                return
            raw = self.rfile.read(size)
            request = json.loads(raw)
            self.rfile = io.BytesIO(raw)
            if request["method"] != "tools/call" or request["params"]["arguments"]["item"] == "blue":
                return super().do_POST()
            response = {"jsonrpc": "2.0", "id": request["id"]}
            if request["params"]["arguments"]["item"] == "green":
                self.server.calls.append("green")
                response["result"] = {"content": [{"type": "text", "text": "sample-failure"}], "isError": True}
            else:
                response["error"] = {"code": -32602, "message": "sample-invalid"}
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    endpoint = urlsplit("http://127.0.0.1:18080/inventory/mcp")
    first, second = [Client(value, endpoint) for value in json.load(sys.stdin)]
    with HTTPServer(("127.0.0.1", 18333), Receiver) as receiver:
        thread = threading.Thread(target=receiver.serve_forever)
        thread.start()
        try:
            with inventory(18081, Sample) as server:
                end = time.monotonic() + 10
                while not {14317, 18080}.issubset(listeners()):
                    require(time.monotonic() < end, "listeners")
                    time.sleep(0.1)
                first.initialize()
                second.initialize()
                require(first.session != second.session, "sessions")
                first.call("blue", server.instance)
                result = second.post("tools/call", {"name": "lookup", "arguments": {"item": "green"}}, 3)
                require(result.get("isError") is True, "tool")
                check_protocol(first, workstation_probe)
                end = time.monotonic() + 15
                while sum(len(s["logRecords"]) for e in exports for r in json.loads(e)["resourceLogs"]
                          for s in r["scopeLogs"]) < 3:
                    require(time.monotonic() < end, "export")
                    time.sleep(0.1)
        finally:
            receiver.shutdown()
            thread.join()
    print(json.dumps(exports))


if __name__ == "__main__":
    run()
