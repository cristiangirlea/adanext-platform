"""Offline contract checks for the disposable workstation acceptance fixture."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from email.message import Message
from http.client import HTTPConnection, HTTPResponse
import io
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from modules.gateway.tests import workstation as runner, workstation_probe as probe


ENDPOINT = urlsplit("http://127.0.0.1:18080/inventory/mcp")


class FixtureTest(unittest.TestCase):
    def setUp(self):
        self.commands = []
        self.pending = {}
        self.attach = b"passed"
        self.state = b"exited:0"
        self.failure = None
        self.enterContext(patch.object(runner.subprocess, "run", self.engine))

    def engine(self, command, *, input, capture_output, timeout):
        self.assertTrue(capture_output)
        self.assertIn(timeout, (20, 45))
        self.assertEqual(command[0], "docker")
        _, verb, *args = command
        self.commands.append((verb, args, input))
        output = b""
        if verb == "create":
            label = args[args.index("--label") + 1]
            tag = "a" if label.endswith("-gateway") else "b"
            if self.failure == "missing-" + tag:
                return subprocess.CompletedProcess(command, 1, b"", b"private")
            self.pending[label] = tag * 64
            output = self.pending[label].encode()
        elif verb == "start" and args[0] == "-ai":
            output = self.attach
        elif verb == "inspect":
            output = self.state
        elif verb == "ps":
            output = self.pending.get(args[-1].removeprefix("label="), "").encode()
        elif verb == "rm":
            self.assertEqual(args[0], "-f")
            key, = [k for k, v in self.pending.items() if v == args[-1]]
            if self.failure not in (verb, "remains"):
                del self.pending[key]
        elif verb != "start":
            raise AssertionError("unexpected command")
        if (self.failure == verb or (self.failure == "attach" and verb == "start" and args[0] == "-ai")
                or (self.failure == "second" and verb == "create" and tag == "b")):
            raise subprocess.TimeoutExpired(command, timeout, output=b"private")
        return subprocess.CompletedProcess(command, 0, output, b"")

    def invoke(self, expected, argv=()):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(runner.main(argv), expected)
        if expected:
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("private", err.getvalue())
            self.assertEqual(len(err.getvalue().splitlines()), 1)
            return err.getvalue()
        else:
            self.assertIn("two sessions", out.getvalue())
            self.assertEqual(err.getvalue(), "")

    def check_route(self, service, gateway_port, backend_port, admin, metrics, readiness):
        gateway, client = [args for verb, args, _ in self.commands if verb == "create"]
        listeners = {"admin": f"127.0.0.1:{admin}", "metrics": f"127.0.0.1:{metrics}",
                     "readiness": f"127.0.0.1:{readiness}"}
        backend = f"http://127.0.0.1:{backend_port}/mcp"
        self.assertEqual(json.loads(client[-1]), {
            "service": service, "transport": "streamable-http", "listeners": listeners,
            "backend_url": backend, "client_url": f"http://127.0.0.1:{gateway_port}/{service}/mcp",
        })
        config = json.loads(gateway[-1])
        self.assertEqual(config["gateways"]["default"], {"bindAddress": "127.0.0.1", "port": gateway_port})
        self.assertEqual(config["config"], {"adminAddr": listeners["admin"], "statsAddr": listeners["metrics"],
                                            "readinessAddr": listeners["readiness"], "enableIpv6": False})
        route, = config["routes"]
        self.assertEqual(route["matches"], [{"path": {"exact": f"/{service}/mcp"}}])
        self.assertEqual(route["backends"][0]["mcp"]["targets"], [{"name": service, "mcp": {"host": backend}}])

    def test_custom_pair_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "profile.toml")
            path.write_text('service = "warehouse-2"\ngateway = 28400\nbackend = 28401\n'
                            'admin = 28402\nmetrics = 28403\nreadiness = 28404\n', encoding="utf-8")
            self.invoke(0, [str(path)])
        self.assertFalse(self.pending)
        self.check_route("warehouse-2", 28400, 28401, 28402, 28403, 28404)

    def test_isolated_pair_and_cleanup(self):
        self.invoke(0)
        self.check_route("inventory", 18080, 18081, 15000, 15020, 15021)
        self.assertFalse(self.pending)
        gateway, client = [args for verb, args, _ in self.commands if verb == "create"]
        self.assertEqual(gateway[gateway.index("--network") + 1], "none")
        self.assertEqual(client[client.index("--network") + 1], "container:" + "a" * 64)
        for args, image in ((gateway, runner.GATEWAY), (client, runner.PYTHON)):
            self.assertIn(image, args)
            self.assertRegex(image, r":.+@sha256:[a-f0-9]{64}$")
            self.assertEqual(args[args.index("--pull") + 1], "never")
            self.assertIn("--read-only", args)
            self.assertTrue(set(args).isdisjoint({"--publish", "-p", "--volume", "-v", "--mount", "--privileged"}))
        config = json.loads(gateway[-1])
        self.assertEqual(config["gateways"]["default"]["bindAddress"], "127.0.0.1")
        for field in ("adminAddr", "statsAddr", "readinessAddr"):
            self.assertTrue(config["config"][field].startswith("127.0.0.1:"))
        policy = config["routes"][0]["policies"]["apiKey"]
        self.assertEqual(policy["mode"], "strict")
        supplied, = [data for _, _, data in self.commands if data]
        self.assertEqual(policy["keys"], [{"keyHash": "sha256:" + runner.hashlib.sha256(supplied).hexdigest()}])
        self.assertFalse(any(supplied.decode() in value for _, args, _ in self.commands for value in args))
        self.assertEqual([args[-1] for verb, args, _ in self.commands if verb == "rm"], ["b" * 64, "a" * 64])

    def test_timeout_and_partial_create_clean_up(self):
        for verb in ("create", "start", "inspect", "attach", "second"):
            self.failure = verb
            self.invoke(1)
            self.assertFalse(self.pending)

    def test_bad_output_or_exit_status_fails(self):
        for self.attach, self.state in [(b"private", b"exited:0"), (b"passed", b"exited:1"), (b"", b"running:0")]:
            self.invoke(1)
            self.assertFalse(self.pending)

    def test_cleanup_failure_still_attempts_both_containers(self):
        self.failure = "rm"
        self.invoke(1)
        self.assertEqual([verb for verb, _, _ in self.commands].count("rm"), 2)

    def test_remaining_containers_fail_cleanup(self):
        self.failure = "remains"
        self.invoke(1)
        self.assertEqual(len(self.pending), 2)
        self.assertEqual([verb for verb, _, _ in self.commands].count("rm"), 2)

    def test_missing_image_preserves_diagnostic_after_cleanup(self):
        for tag in ("a", "b"):
            with self.subTest(tag=tag):
                self.commands.clear()
                self.failure = "missing-" + tag
                self.assertEqual(self.invoke(1), "workstation: check Docker and both pinned local images\n")
                self.assertFalse(self.pending)
                verbs = [verb for verb, _, _ in self.commands]
                self.assertEqual(verbs.count("create"), 1 if tag == "a" else 2)
                self.assertEqual(verbs.count("rm"), 0 if tag == "a" else 1)
                self.assertEqual(verbs.count("ps"), 2 if tag == "a" else 3)

    def test_missing_engine_or_image(self):
        for problem in ({"side_effect": FileNotFoundError("private")},
                        {"return_value": subprocess.CompletedProcess([], 1, b"", b"private")}):
            with patch.object(runner.subprocess, "run", **problem):
                self.invoke(1)


class InventoryTest(unittest.TestCase):
    def call(self, server, item):
        body = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "lookup", "arguments": {"item": item}}})
        with closing(HTTPConnection(probe.HOST, server.server_port, timeout=3)) as client:
            client.request("POST", "/mcp", body)
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                result = json.loads(response.read())["result"]
                self.assertEqual(result["content"], [{"type": "text", "text": server.instance + ":" + item}])

    def test_real_inventory_accepts_one_pair(self):
        with probe.inventory(0) as server:
            self.call(server, "blue")
            self.call(server, "green")

    def test_reject_incomplete_call_history(self):
        with self.assertRaisesRegex(probe.Failure, "calls"):
            with probe.inventory(0) as server:
                self.call(server, "blue")
        self.assertEqual(server.calls, ["blue"])

    def test_authorization_at_backend_invalidates_both_methods(self):
        for method in ("GET", "POST"):
            with self.subTest(method=method), self.assertRaisesRegex(probe.Failure, "calls"):
                with probe.inventory(0) as server:
                    self.call(server, "blue")
                    self.call(server, "green")
                    with closing(HTTPConnection(probe.HOST, server.server_port, timeout=3)) as client:
                        client.request(method, "/mcp", headers={"Authorization": "synthetic"})
                        with client.getresponse() as response:
                            self.assertEqual(response.status, 400)
                    self.assertTrue(server.forwarded)

    def test_delayed_third_call_is_counted_before_final_check(self):
        entered = threading.Event()
        release = threading.Event()

        class Delayed(probe.Inventory):
            def do_POST(self):
                if len(self.server.calls) == 2:
                    entered.set()
                    if not release.wait(5):
                        return
                super().do_POST()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaisesRegex(probe.Failure, "calls"):
                with probe.inventory(0, Delayed) as server:
                    close = server.server_close

                    def release_on_close():
                        release.set()
                        close()

                    server.server_close = release_on_close
                    self.call(server, "blue")
                    self.call(server, "green")
                    pending = pool.submit(self.call, server, "blue")
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(server.calls, ["blue", "green"])
            pending.result(timeout=3)
            self.assertEqual(server.calls, ["blue", "green", "blue"])


class ProtocolTest(unittest.TestCase):
    def test_declared_length_must_be_complete_even_for_valid_json(self):
        body = b'{"jsonrpc":"2.0","id":1,"result":{}}'
        for declared in (len(body), len(body) + 1):
            sock = Mock()
            head = f"HTTP/1.1 200 OK\r\nContent-Length: {declared}\r\n\r\n".encode()
            sock.makefile.return_value = io.BytesIO(head + body)
            with HTTPResponse(sock) as reply:
                reply.begin()
                if declared == len(body):
                    self.assertEqual(probe.read_reply(reply), body)
                else:
                    with self.assertRaisesRegex(probe.Failure, "length"):
                        probe.read_reply(reply)

    def test_duplicate_or_conflicting_framing_is_rejected(self):
        for field, value in (("Content-Length", "2"), ("Content-Length", "3"),
                             ("Transfer-Encoding", "chunked")):
            with self.subTest(field=field, value=value):
                headers = Message()
                headers["Content-Length"] = "2"
                headers[field] = value
                response = Mock(headers=headers)
                response.read.return_value = b"{}"
                with self.assertRaisesRegex(probe.Failure, "length"):
                    probe.read_reply(response)

    def test_json_and_stream_replies(self):
        data = b'{"jsonrpc":"2.0","id":1,"result":{"answer":42}}'
        self.assertEqual(probe.parse("application/json", data, 1), {"answer": 42})
        event = b"event: message\r\ndata: " + data + b"\r\n\r\n"
        self.assertEqual(probe.parse("text/event-stream", event, 1), {"answer": 42})
        for media, body in (("text/plain", data), ("text/event-stream", event * 2),
                            ("text/event-stream", event.rstrip()), ("text/event-stream", event[:-2]),
                            ("application/json", data.replace(b'"id":1', b'"id":true')),
                            ("application/json", data.replace(b'"result"', b'"error"')),
                            ("application/json", b" " * probe.MAX_BODY + data)):
            with self.assertRaises(probe.Failure):
                probe.parse(media, body, 1)
        with self.assertRaises(probe.Failure):
            probe.parse("application/json", data, 2)

    def test_no_call_on_unexpected_inventory(self):
        for result in ({"tools": []}, {"tools": [probe.TOOL, probe.TOOL]},
                       {"tools": [dict(probe.TOOL, description="changed")]},
                       {"tools": [dict(probe.TOOL, annotations={"readOnlyHint": 1})]},
                       {"tools": [dict(probe.TOOL, inputSchema=dict(probe.TOOL["inputSchema"],
                                                                   additionalProperties=0))]},
                       {"tools": [probe.TOOL], "nextCursor": ""},
                       {"tools": [probe.TOOL], "nextCursor": "another"}):
            client = probe.Client("test", ENDPOINT)
            with patch.object(client, "post", return_value=result) as post, self.assertRaises(probe.Failure):
                client.call("blue", "same")
            post.assert_called_once_with("tools/list", {}, 2)

    def test_wrong_instance_or_error_result_fails(self):
        for result in ({"content": [{"type": "text", "text": "different:blue"}]},
                       {"content": [{"type": "text", "text": "same:blue"}], "isError": True}):
            client = probe.Client("test", ENDPOINT)
            with patch.object(client, "post", side_effect=[{"tools": [probe.TOOL]}, result]):
                with self.assertRaises(probe.Failure):
                    client.call("blue", "same")

    def test_only_the_expected_ipv4_loopback_listeners(self):
        local = "header\n0: 0100007F:46A0 00000000:0000 0A\n"
        with patch.object(Path, "read_text", side_effect=[local, "header\n"]):
            self.assertEqual(probe.listeners(), {18080})
        for rows in ([local.replace("0100007F", "00000000"), ""], ["", local]):
            with patch.object(Path, "read_text", side_effect=rows), self.assertRaises(probe.Failure):
                probe.listeners()

    def test_require_distinct_sessions(self):
        with patch.object(probe, "Client") as factory:
            clients = [Mock(session="same"), Mock(session="same")]
            factory.side_effect = clients
            with self.assertRaisesRegex(probe.Failure, "distinct"):
                probe.exercise(SimpleNamespace(), "test", ENDPOINT)
            for client in clients:
                client.call.assert_not_called()

    def test_each_client_sends_its_own_session(self):
        for endpoint in (ENDPOINT, urlsplit("http://127.0.0.1:28400/warehouse-2/mcp")):
            with self.subTest(endpoint=endpoint):
                self.check_sessions(endpoint)

    def check_sessions(self, endpoint):
        def reply(result=None, session=None):
            response = Mock(status=202 if result is None else 200, headers=Message())
            response.headers["Content-Type"] = "application/json"
            if session:
                response.headers["Mcp-Session-Id"] = session
            response.read.return_value = b"" if result is None else json.dumps(
                {"jsonrpc": "2.0", "id": result[0], "result": result[1]}).encode()
            return nullcontext(response)

        replies = []
        for sid in ("first", "second"):
            init = {"protocolVersion": probe.VERSION, "capabilities": {"tools": {}}}
            replies.extend((reply((1, init), sid), reply()))
        for item in ("blue", "green"):
            result = {"content": [{"type": "text", "text": "one:" + item}]}
            replies.extend((reply((2, {"tools": [probe.TOOL]})), reply((3, result))))
        server = SimpleNamespace(instance="one", calls=["blue", "green"], forwarded=False)
        with patch.object(probe, "HTTPConnection") as factory:
            connection = factory.return_value
            connection.getresponse.side_effect = replies
            probe.exercise(server, "test", endpoint)
            self.assertEqual(factory.call_count, 8)
            for request in factory.call_args_list:
                self.assertEqual(request.args, ("127.0.0.1", endpoint.port))
            observed = []
            for call in connection.request.call_args_list:
                method, path, body, headers = call.args
                self.assertEqual((method, path), ("POST", endpoint.path))
                self.assertEqual(headers["Authorization"], "Bearer test")
                rpc = json.loads(body)["method"]
                if rpc == "initialize":
                    self.assertNotIn("MCP-Protocol-Version", headers)
                else:
                    self.assertEqual(headers["MCP-Protocol-Version"], "2025-06-18")
                observed.append((rpc, headers.get("Mcp-Session-Id")))
        self.assertEqual(observed, [
            ("initialize", None), ("notifications/initialized", "first"),
            ("initialize", None), ("notifications/initialized", "second"),
            ("tools/list", "first"), ("tools/call", "first"),
            ("tools/list", "second"), ("tools/call", "second"),
        ])

    def test_redirect_is_not_followed(self):
        with patch.object(probe, "HTTPConnection") as factory:
            connection = factory.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 302
            with self.assertRaises(probe.Failure):
                probe.Client("test", ENDPOINT).initialize()
            factory.assert_called_once_with("127.0.0.1", 18080, timeout=4)
            self.assertEqual(connection.request.call_count, 1)

    def test_initialize_needs_one_session_and_expected_version(self):
        for sessions, version in (([], probe.VERSION), (["one", "two"], probe.VERSION), (["one"], "other")):
            with patch.object(probe, "HTTPConnection") as factory:
                response = factory.return_value.getresponse.return_value.__enter__.return_value
                response.status = 200
                response.headers = Message()
                response.headers["Content-Type"] = "application/json"
                for sid in sessions:
                    response.headers["Mcp-Session-Id"] = sid
                result = {"protocolVersion": version, "capabilities": {"tools": {}}}
                response.read.return_value = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()
                with self.assertRaises(probe.Failure):
                    probe.Client("test", ENDPOINT).initialize()
