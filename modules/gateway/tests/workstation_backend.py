"""Synthetic authenticated inventory backend for the isolated service trial."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workstation_probe as probe


class Protected(probe.Inventory):
    def parse_request(self):
        if not BaseHTTPRequestHandler.parse_request(self):
            return False
        if self.headers.get_all("Authorization") != ["Bearer " + self.server.token]:
            self.send_error(401)
            return False
        return True

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        message = json.loads(raw)
        if (message["method"] == "tools/call" and self.server.allow_exit
                and message["params"]["arguments"]["item"] in ("fixture-exit", "fixture-clean")):
            # Acknowledge this fixture-only call before the planned interruption.
            reply = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {
                "content": [{"type": "text", "text": "exiting"}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
            self.wfile.flush()
            time.sleep(0.5)
            os._exit(0 if message["params"]["arguments"]["item"] == "fixture-clean" else 17)
        if message["method"] != "tools/call" or message["params"]["arguments"]["item"] != "idle":
            source = self.rfile
            try:
                self.rfile = io.BytesIO(raw)
                super().do_POST()
            finally:
                self.rfile = source
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.flush()
        time.sleep(12)
        response = {"jsonrpc": "2.0", "id": message["id"], "result": {
            "content": [{"type": "text", "text": self.server.instance + ":idle"}]}}
        self.wfile.write(b"data: " + json.dumps(response).encode() + b"\n\n")


if __name__ == "__main__":
    with ThreadingHTTPServer((probe.HOST, int(os.environ["WORKSTATION_PORT"])), Protected) as server:
        server.token = Path(os.environ["WORKSTATION_TOKEN_FILE"]).read_text(encoding="ascii")
        server.allow_exit = sys.argv[1:] == ["--allow-fixture-exit"]
        server.calls = []
        server.instance = str(os.getpid())
        server.serve_forever()
