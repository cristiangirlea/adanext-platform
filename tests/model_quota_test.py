"""Two loopback chat adapters sharing a disposable, network-isolated Valkey instance."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import threading
import time
import unittest

from modules.gateway.admin import model_quota as quota, model_route as route
from model_route_test import CHAT, Provider, SCOPES, serving
from model_stream_test import DONE, FIRST, LAST, Provider as StreamProvider
from platformctl.common import load_toml
from platformctl.registry import Registry
from support import ROOT


REGISTRY = Path(ROOT, "config", "registry.example.toml")
MANIFEST = Path(ROOT, "modules", "ratelimit", "base", "ratelimit.yaml")


def docker(*args, timeout=30):
    return subprocess.run(["docker", *args], check=True, capture_output=True, timeout=timeout,
                          text=True, encoding="utf-8").stdout.strip()


def synthetic_count(provider, deployment, messages):
    return 3


class ContractTest(unittest.TestCase):
    def test_require_valid_counts_and_adapters(self):
        for value in (0, -1, True, 2.5, quota.MAX_COUNT + 1):
            with self.assertRaises(ValueError):
                quota.ValkeyQuota(int, synthetic_count, value)
        with self.assertRaises(ValueError):
            quota.ValkeyQuota(None, synthetic_count, 4)
        with self.assertRaises(ValueError):
            quota.ValkeyQuota(int, None, 4)
        with self.assertRaises(ValueError):
            route.LocalRoute(Registry(load_toml(REGISTRY)), SCOPES.get, {}, quota=False)

    def test_exact_arguments_and_no_message_text_sent_to_store(self):
        seen = []
        calls = []
        book = Registry(load_toml(REGISTRY))
        resolved = book.resolve("acme", "notes", "test", "summary")

        def counter(*args):
            seen.append(args)
            return 3

        def evaluate(*args):
            calls.append(args)
            return 0

        adapter = quota.ValkeyQuota(evaluate, counter, 7)
        self.assertIsNone(adapter.admit(resolved, CHAT["messages"]))
        self.assertEqual(seen, [("fixture", "summary-test", CHAT["messages"])])
        self.assertEqual(calls, [(quota.RESERVE, 1, quota.registration_key(resolved), 30, 12000, 10, 60)])
        for field in ("company", "application", "environment"):
            self.assertNotEqual(quota.registration_key(resolved), quota.registration_key({**resolved, field: "other"}))
        for field in ("requests_per_minute", "tokens_per_minute"):
            with self.assertRaises(ValueError):
                adapter.admit({**resolved, field: quota.MAX_COUNT + 1}, CHAT["messages"])
        self.assertEqual(len(calls), 1)


class SharedQuotaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = MANIFEST.read_text(encoding="utf-8")
        image, = re.findall(r"image: (docker.io/valkey/valkey:[^\s@]+@sha256:[0-9a-f]{64})", manifest)
        cls.container = docker("run", "-d", "--rm", "--network", "none", "--read-only", "--tmpfs", "/data",
                               image, "valkey-server", "--save", "", "--appendonly", "no",
                               "--maxmemory-policy", "noeviction", timeout=120)
        cls.addClassCleanup(docker, "rm", "-f", cls.container)
        for _ in range(25):
            try:
                if cls.command("PING") == "PONG":
                    return
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.1)
        raise RuntimeError("local quota store did not start")

    @classmethod
    def command(cls, *args):
        return docker("exec", cls.container, "valkey-cli", "--raw", *map(str, args))

    @classmethod
    def evaluate(cls, *args):
        return int(cls.command("EVAL", *args))

    def setUp(self):
        data = load_toml(REGISTRY)
        for row in data["application"]:
            row.update(requests_per_minute=3, tokens_per_minute=30)
        self.book = Registry(data)
        self.key = quota.registration_key(self.book.resolve("acme", "notes", "test", "summary"))
        self.live = quota.registration_key(self.book.resolve("acme", "notes", "live", "summary"))
        self.command("DEL", self.key, self.live)
        provider = ThreadingHTTPServer((route.LOOPBACK, 0), Provider)
        provider.calls = []
        provider.code = 200
        provider.body = None
        provider.media = "application/json"
        provider.extra = 0
        provider.delay = False
        self.provider = self.enterContext(serving(provider))
        self.ports = {"fixture": provider.server_port}
        self.gateway_stack = self.enterContext(ExitStack())
        self.gateways = [self.replica(), self.replica()]

    def replica(self, counter=synthetic_count, evaluate=None):
        adapter = quota.ValkeyQuota(evaluate or self.evaluate, counter, 7)
        gateway = route.LocalRoute(self.book, SCOPES.get, self.ports, quota=adapter)
        return self.gateway_stack.enter_context(serving(gateway))

    def post(self, gateway, caller="demo-test", **changes):
        with closing(HTTPConnection(route.LOOPBACK, gateway.server_port, timeout=15)) as client:
            client.request("POST", route.CHAT, json.dumps(dict(CHAT, **changes)),
                           {"Authorization": "Bearer " + caller, "Content-Type": "application/json"})
            with client.getresponse() as reply:
                return reply.status, json.loads(reply.read()).get("error", {}).get("code")

    def test_two_replicas_one_atomic_limit_and_an_independent_registration(self):
        # Only the request budget should bind, even if all six requests went through.
        data = load_toml(REGISTRY)
        for row in data["application"]:
            row.update(requests_per_minute=3, tokens_per_minute=300)
        for gateway in self.gateways:
            gateway.registry = Registry(data)
        barrier = threading.Barrier(6, timeout=10)

        def ask(i):
            barrier.wait()
            return self.post(self.gateways[i % 2], model=("summary", "draft")[i % 2])

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(ask, range(6)))
        self.assertCountEqual(outcomes, [(200, None)] * 3 + [(429, "request_limit")] * 3)
        self.assertEqual(self.post(self.gateways[1], stream=True), (429, "request_limit"))
        self.assertEqual(len(self.provider.calls), 3)
        self.assertEqual(self.command("GET", self.key), "3:30")
        self.assertEqual(self.post(self.gateways[1], caller="demo-live"), (200, None))
        self.assertEqual(self.command("GET", self.live), "1:10")
        self.assertTrue(all(call[2]["max_tokens"] == 7 for call in self.provider.calls))

    def test_concurrent_applications_ordinary_then_streamed(self):
        self.check_concurrent_applications(first_stream=False)

    def test_concurrent_applications_streamed_then_ordinary(self):
        self.check_concurrent_applications(first_stream=True)

    def check_concurrent_applications(self, first_stream):
        # Same company, environment, alias and deployment. Only the application differs.
        notes = next(row for row in load_toml(REGISTRY)["application"] if row["environment"] == "test")
        notes.update(requests_per_minute=3, tokens_per_minute=120)
        other = dict(notes, application="other", requests_per_minute=10, tokens_per_minute=36)
        data = {"application": [notes, other]}
        book = Registry(data)
        other_key = quota.registration_key(book.resolve("acme", "other", "test", "summary"))
        self.command("DEL", other_key)
        self.addCleanup(self.command, "DEL", self.key, other_key)
        # Cleanups run in reverse order. Join late handlers before deleting their counters,
        # even when a client fails before the explicit close below.
        self.addCleanup(self.gateway_stack.close)
        callers = ("demo-test", "demo-other")
        jobs = [(caller, index) for caller in callers for index in range(2)]
        barrier = threading.Barrier(len(jobs), timeout=10)

        def evaluate(*args):
            # Neither replica can spend the budget before all four requests reach the store.
            barrier.wait()
            return self.evaluate(*args)

        def count(provider, deployment, messages):
            return 5 if messages[0]["content"].startswith("other ") else 3

        events = [[], []]
        for index, gateway in enumerate(self.gateways):
            gateway.registry = Registry(data)
            gateway.quota = quota.ValkeyQuota(evaluate, count, 7)
            gateway.sink = events[index].append
            # Closing the replicas must join the handlers, including their final trace writes.
            gateway.daemon_threads = False

        def send(caller, index, stream):
            app = SCOPES[caller].application
            message = {"role": "user", "content": f"{app} {index}"}
            body = json.dumps(dict(CHAT, messages=[message], stream=stream))
            port = self.gateways[index].server_port
            with closing(HTTPConnection(route.LOOPBACK, port, timeout=20)) as client:
                client.request("POST", route.CHAT, body, {"Authorization": "Bearer " + caller,
                                                          "Content-Type": "application/json"})
                with client.getresponse() as reply:
                    tid = reply.getheader("X-Trace-Id")
                    payload = reply.read()
                    if reply.status == 200:
                        if stream:
                            self.assertTrue(payload.endswith(DONE))
                            self.assertIn(b"Hello ", payload)
                        else:
                            self.assertEqual(json.loads(payload)["choices"][0]["message"]["content"], "Answered λ")
                        outcome = "completed"
                    else:
                        self.assertEqual(reply.status, 429)
                        outcome = json.loads(payload)["error"]["code"]
                    return index, app, tid, reply.status, outcome

        expected_events = [[], []]
        expected_calls = []
        ids = set()
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            for wave, stream in enumerate((first_stream, not first_stream)):
                self.provider.media = "text/event-stream" if stream else "application/json"
                self.provider.body = FIRST + LAST + DONE if stream else None
                pending = [pool.submit(send, caller, index, stream) for caller, index in jobs]
                results = [future.result() for future in pending]
                for app, refusal in (("notes", "request_limit"), ("other", "token_limit")):
                    actual = [(status, code) for _, name, _, status, code in results if name == app]
                    last = (429, refusal) if wave else (200, "completed")
                    self.assertCountEqual(actual, [(200, "completed"), last])
                for index, app, tid, status, outcome in results:
                    self.assertRegex(tid, r"^[0-9a-f]{32}$")
                    self.assertNotIn(tid, ids)
                    ids.add(tid)
                    expected_events[index].append(dict(trace_id=tid, status=status, outcome=outcome,
                                                       company="acme", application=app, environment="test"))
                    if status == 200:
                        expected_calls.append((tid, f"{app} {index}", stream))

        self.gateway_stack.close()
        for index, records in enumerate(events):
            for event in records:
                elapsed = event.pop("elapsed_ms")
                self.assertIs(type(elapsed), int)
                self.assertGreaterEqual(elapsed, 0)
            self.assertCountEqual(records, expected_events[index])
        calls = []
        for _, headers, request in self.provider.calls:
            self.assertEqual(request["model"], "summary-test")
            self.assertEqual(request["max_tokens"], 7)
            parent = headers["traceparent"].split("-")[1]
            calls.append((parent, request["messages"][0]["content"], request["stream"]))
        self.assertCountEqual(calls, expected_calls)
        self.assertEqual(self.command("GET", self.key), "3:30")
        self.assertEqual(self.command("GET", other_key), "3:36")

    def test_token_refusal_never_spends_a_request_or_extends_the_window(self):
        gateway = self.replica(counter=lambda *_: 12)
        self.assertEqual(self.post(gateway), (200, None))
        expires = int(self.command("PEXPIRETIME", self.key))
        self.assertGreater(expires, 0)
        self.assertEqual(self.post(gateway, stream=True), (429, "token_limit"))
        self.assertEqual(self.command("GET", self.key), "1:19")
        self.assertEqual(self.post(self.gateways[0], model="draft"), (200, None))
        self.assertEqual(self.command("GET", self.key), "2:29")
        self.assertEqual(int(self.command("PEXPIRETIME", self.key)), expires)
        self.assertEqual(len(self.provider.calls), 2)
        self.assertEqual(self.command("PEXPIRE", self.key, 1), "1")
        time.sleep(0.02)
        self.assertEqual(self.post(self.gateways[1]), (200, None))
        self.assertEqual(self.command("GET", self.key), "1:10")

    def test_completed_stream_reserves_the_same_budget(self):
        self.provider.media = "text/event-stream"
        self.provider.body = FIRST + LAST + DONE
        with closing(HTTPConnection(route.LOOPBACK, self.gateways[0].server_port, timeout=15)) as client:
            client.request("POST", route.CHAT, json.dumps(dict(CHAT, stream=True)),
                           {"Authorization": "Bearer demo-test", "Content-Type": "application/json"})
            with client.getresponse() as reply:
                self.assertEqual(reply.status, 200)
                self.assertTrue(reply.read().endswith(DONE))
        self.assertEqual(self.provider.calls[0][2]["max_tokens"], 7)
        self.assertEqual(self.command("GET", self.key), "1:10")
        self.provider.media = "application/json"
        self.provider.body = None
        self.assertEqual(self.post(self.gateways[1]), (200, None))
        self.assertEqual(self.command("GET", self.key), "2:20")

    def test_bad_store_counts_and_lost_expiry_are_unavailable(self):
        for value in ("0:0", "99999999999999999:1", "1:99999999999999999"):
            self.command("SET", self.key, value, "EX", 60)
            self.assertEqual(self.post(self.gateways[0]), (503, "quota_unavailable"))
        self.command("SET", self.key, "1:10")
        self.assertEqual(self.post(self.gateways[0]), (503, "quota_unavailable"))
        self.assertFalse(self.provider.calls)

    def test_provider_throttle_after_stream_admission_is_distinct(self):
        self.provider.code = 429
        self.provider.body = b"private provider reply"
        self.assertEqual(self.post(self.gateways[0], stream=True), (429, "provider_rate_limited"))
        self.assertEqual(self.command("GET", self.key), "1:10")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertTrue(self.provider.calls[0][2]["stream"])

    def test_no_reservation_for_denied_or_oversized_work(self):
        self.assertEqual(self.post(self.gateways[0], caller="demo-elsewhere"), (403, "route_denied"))
        self.assertEqual(self.post(self.gateways[1], max_tokens=50), (400, "invalid_chat"))
        self.assertEqual(self.post(self.replica(counter=lambda *_: 24)), (429, "token_limit"))
        self.assertEqual(self.command("EXISTS", self.key), "0")
        self.assertFalse(self.provider.calls)

    def test_provider_failure_keeps_the_reservation(self):
        self.provider.code = 503
        self.assertEqual(self.post(self.gateways[0]), (502, "provider_error"))
        self.assertEqual(self.command("GET", self.key), "1:10")

    def test_cancelling_a_stream_keeps_the_reservation(self):
        provider = ThreadingHTTPServer((route.LOOPBACK, 0), StreamProvider)
        provider.calls = []
        provider.status = 200
        provider.media = "text/event-stream"
        provider.before_headers = False
        provider.idle = True
        provider.sent = threading.Event()
        provider.closed = threading.Event()
        provider.first = FIRST
        with serving(provider):
            self.ports = {"fixture": provider.server_port}
            gateway = self.replica()
            with closing(HTTPConnection(route.LOOPBACK, gateway.server_port, timeout=15)) as client:
                client.request("POST", route.CHAT, json.dumps(dict(CHAT, stream=True)),
                               {"Authorization": "Bearer demo-test", "Content-Type": "application/json"})
                with client.getresponse() as reply:
                    self.assertEqual(reply.status, 200)
                    self.assertTrue(reply.readline().startswith(b"data: "))
            self.assertTrue(provider.closed.wait(2))
        self.assertEqual(self.command("GET", self.key), "1:10")

    def test_unavailable_route_and_large_request_do_not_charge(self):
        self.gateways[0].providers.clear()
        self.assertEqual(self.post(self.gateways[0]), (503, "provider_unavailable"))
        large = [{"role": "user", "content": "x" * route.MAX_BODY}]
        self.assertEqual(self.post(self.gateways[1], messages=large), (413, "request_too_large"))
        self.assertFalse(self.provider.calls)
        self.assertEqual(self.command("EXISTS", self.key), "0")

    def test_lost_store_reply_does_not_retry_or_call_provider(self):
        def lose_reply(*args):
            self.evaluate(*args)
            raise TimeoutError

        self.assertEqual(self.post(self.replica(evaluate=lose_reply)), (503, "quota_unavailable"))
        self.assertEqual(self.command("GET", self.key), "1:10")
        self.assertFalse(self.provider.calls)

    def test_accounting_errors_stop_both_modes(self):
        def offline(*args):
            raise TimeoutError("private accounting diagnostic")

        self.command("SET", self.key, "unavailable")
        for gateway in (self.gateways[0], self.replica(counter=lambda *_: True),
                        self.replica(evaluate=offline), self.replica(evaluate=lambda *_: False)):
            for streaming in (False, True):
                self.assertEqual(self.post(gateway, stream=streaming), (503, "quota_unavailable"))
        self.assertFalse(self.provider.calls)
