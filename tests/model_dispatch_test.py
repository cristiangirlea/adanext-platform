"""Ordinary and streamed dispatch through a shared, disposable mutual TLS store."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from queue import Queue
import socket
from threading import Event, Thread
from unittest.mock import Mock, patch

import model_route_test as chat
import model_store_test as stores
import model_stream_test as streaming
from modules.gateway.admin import model_admission as slots, model_quota as quota, model_route as route


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(self.path)
        if self.path == "/v1/messages/count_tokens":
            self.server.counting.set()
            self.server.count_ready.wait(5)
            body = {"input_tokens": 8}
        elif self.server.malformed:
            body = {}
        elif self.server.throttle:
            self.send_response(429)
            self.end_headers()
            return
        elif data["stream"]:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(streaming.FIRST)
            self.server.started.set()
            if self.server.broken_stream:
                self.wfile.write(b"data: {}\n\n" + streaming.LAST + streaming.DONE)
                return
            if self.server.idle:
                self.connection.settimeout(4)
                try:
                    if not self.connection.recv(1):
                        self.server.disconnected.set()
                except ConnectionError:
                    self.server.disconnected.set()
                except TimeoutError:
                    self.server.disconnect_timeout.set()
                return
            self.server.release.wait(self.server.stream_wait)
            self.wfile.write(streaming.LAST + streaming.DONE)
            return
        else:
            self.server.started.set()
            if self.server.idle:
                self.server.release.wait(5)
                return
            self.server.release.wait(5)
            body = {"model": data["model"], "choices": [{"finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Hello "}}]}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


class DispatchTest(stores.StoreFixture):
    @classmethod
    def setUpClass(cls):
        cls.options = cls.start_store()

    def setUp(self):
        self.provider = self.enterContext(chat.serving(ThreadingHTTPServer((route.LOOPBACK, 0), Provider)))
        self.provider.calls = []
        self.provider.stream_wait = 5
        self.provider.throttle = False
        self.provider.malformed = False
        self.provider.broken_stream = False
        self.provider.idle = False
        self.provider.started = Event()
        self.provider.disconnected = Event()
        self.provider.disconnect_timeout = Event()
        self.provider.counting = Event()
        self.provider.release = Event()
        self.provider.release.set()
        self.provider.count_ready = Event()
        self.provider.count_ready.set()
        self.events = Queue()
        self.store = slots.AdmissionStore(**self.options)
        self.admission = slots.Admission(self.store, 3000)
        data = chat.load_toml(stores.model_quota_test.REGISTRY)
        row = data["application"][0]
        data["application"] = [row, dict(row, application="other")]
        self.book = chat.Registry(data)
        self.target = self.book.resolve("acme", "notes", "test", "summary")
        self.counter = route.LlamaCppCounter("fixture", "summary-test", self.provider.server_port)
        self.gateway = self.replica(self.admission)

    def replica(self, admission):
        server = route.LocalRoute(self.book, chat.SCOPES.get, {"fixture": self.provider.server_port},
                                  quota=quota.ValkeyQuota(admission.store, self.counter, 12),
                                  admission=admission, sink=self.events.put)
        return self.enterContext(chat.serving(server))

    def send(self, gateway, caller="demo-test", stream=False, alias="summary", *, timeout=8):
        client = HTTPConnection(route.LOOPBACK, gateway.server_port, timeout=timeout)
        client.request("POST", route.CHAT, json.dumps(dict(chat.CHAT, stream=stream, model=alias)),
                       {"Authorization": "Bearer " + caller, "Content-Type": "application/json"})
        return client

    def post(self, *args, **kwargs):
        with closing(self.send(*args, **kwargs)) as client, client.getresponse() as response:
            body = response.read()
            if response.status == 200:
                self.assertIn(b"Hello ", body)
                if kwargs.get("stream"):
                    self.assertIn(b"[DONE]", body)
                return 200, None
            return response.status, json.loads(body)["error"]["code"]

    def event(self, outcome):
        entry = self.events.get(timeout=4)
        self.assertEqual(entry["outcome"], outcome)
        for private in ("demo-test", "Synthetic", "Hello ", "summary-test", "nonce"):
            self.assertNotIn(private, str(entry))
        return entry

    def observe_queue(self, store):
        queued = Event()
        original = store.change

        def observe(*args):
            result = original(*args)
            if result == slots.QUEUED:
                queued.set()
            return result

        self.enterContext(patch.object(store, "change", observe))
        return queued

    def test_both_modes_hold_the_slot_through_the_response(self):
        second = self.replica(slots.Admission(slots.AdmissionStore(**self.options), 3000))
        queued = self.observe_queue(second.admission.store)
        with ThreadPoolExecutor(2) as pool:
            for stream in (False, True):
                self.provider.calls.clear()
                self.provider.started.clear()
                self.provider.release.clear()
                queued.clear()
                first = pool.submit(self.post, self.gateway, stream=stream)
                try:
                    self.assertTrue(self.provider.started.wait(4))
                    waiting = pool.submit(self.post, second, "demo-other", stream=not stream)
                    self.assertTrue(queued.wait(4))
                    self.assertEqual(self.provider.calls, ["/v1/messages/count_tokens", route.CHAT])
                    self.assertFalse(waiting.done())
                finally:
                    self.provider.release.set()
                self.assertEqual(first.result(), (200, None))
                self.assertEqual(waiting.result(), (200, None))
                events = [self.event("completed") for _ in range(2)]
                self.assertCountEqual([e["application"] for e in events], ["notes", "other"])
                for entry in events:
                    self.assertFalse(entry["admission_lost"])
                    self.assertEqual(entry["reserved"], {"input_tokens": 8, "output_tokens": 12})
                    self.assertGreaterEqual(entry["admission_wait_ms"], 0)

    def test_saturation_timeout_and_disconnect_never_count_or_reserve(self):
        with self.admission.grant(self.target, lambda: False):
            self.gateway.admission = slots.Admission(self.store, 500)
            self.assertEqual(self.post(self.gateway), (503, "admission_timeout"))
            self.assertNotIn("reserved", self.event("admission_timeout"))
            self.gateway.admission = self.admission
            queued = self.observe_queue(self.store)
            with closing(self.send(self.gateway, stream=True)):
                self.assertTrue(queued.wait(3))
            self.assertNotIn("reserved", self.event("client_disconnected"))
            tickets = []
            try:
                for _ in range(slots.PER_SCOPE):
                    ticket = slots.Ticket.create(self.target)
                    self.assertEqual(self.store.change("join", ticket, 3000, 2), slots.QUEUED)
                    tickets.append(ticket)
                self.assertEqual(self.post(self.gateway), (429, "admission_full"))
                self.assertNotIn("reserved", self.event("admission_full"))
            finally:
                for ticket in tickets:
                    self.admission.release(ticket)
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.post(self.gateway), (200, None))

    def test_expiry_during_store_io_preserves_the_queue_deadline(self):
        def exchange(action, ticket, wait_ms, timeout):
            if action == "leave":
                return slots.GONE
            clock.monotonic.return_value = finish
            raise TimeoutError

        # Advance only the admission clock. HTTP and thread timeouts stay real.
        for budget, finish, outcome in (
            (100, 0.099, "admission_unavailable"),
            (100, 0.100, "admission_timeout"),
            (100, 0.101, "admission_timeout"),
            (3000, 0.0, "admission_unavailable"),
        ):
            with self.subTest(wait_ms=budget, finish=finish), patch.object(slots, "time") as clock, \
                    patch.object(self.store, "change", side_effect=exchange) as change:
                clock.monotonic.return_value = 0.0
                self.gateway.admission = slots.Admission(self.store, budget)
                response = self.post(self.gateway)
                self.assertNotIn("reserved", self.event(outcome))
                self.assertEqual(response, (503, outcome))
                self.assertFalse(self.provider.calls)
                self.assertEqual(change.call_count, 2)
                join, leave = change.call_args_list
                ticket = join.args[1]
                self.assertEqual(join.args, ("join", ticket, budget, budget / 1000))
                self.assertEqual(leave.args, ("leave", ticket, budget, slots.CLEANUP_SECONDS))

    def test_denial_before_join_and_no_uncoordinated_fallback(self):
        with patch.object(self.store, "change", side_effect=OSError) as change:
            self.assertEqual(self.post(self.gateway, alias="absent"), (403, "route_denied"))
            change.assert_not_called()
            self.assertNotIn("admission_wait_ms", self.event("route_denied"))
            self.assertEqual(self.post(self.gateway), (503, "admission_unavailable"))
            self.assertNotIn("reserved", self.event("admission_unavailable"))
        self.assertFalse(self.provider.calls)
        self.gateway.admission = None
        for stream in (False, True):
            self.assertEqual(self.post(self.gateway, stream=stream), (200, None))
            entry = self.event("completed")
            self.assertNotIn("admission_wait_ms", entry)
            self.assertNotIn("admission_lost", entry)

    def test_recheck_binding_before_count(self):
        for result, status, code in ((None, 401, "unauthenticated"),
                                     (chat.SCOPES["demo-other"], 403, "route_denied"),
                                     (route.ScopeDenied(), 403, "route_denied"),
                                     (OSError(), 503, "identity_unavailable")):
            self.gateway.authenticate = Mock(side_effect=[chat.SCOPES["demo-test"], result])
            self.assertEqual(self.post(self.gateway), (status, code))
            self.assertFalse(self.event(code)["admission_lost"])
        self.assertFalse(self.provider.calls)

    def test_renew_while_streaming_and_release_after_completion(self):
        self.provider.release.clear()
        change = self.store.change

        def observe(action, *args):
            result = change(action, *args)
            if action == "renew" and result == slots.GRANTED and self.provider.started.is_set():
                self.provider.release.set()
            return result

        with patch.object(slots, "RENEW_SECONDS", 0.05), patch.object(self.store, "change", observe):
            self.assertEqual(self.post(self.gateway, stream=True), (200, None))
            self.assertTrue(self.provider.release.is_set())
            self.assertFalse(self.event("completed")["admission_lost"])
        self.assertEqual(self.post(self.gateway), (200, None))

    def test_loss_after_reservation_stops_generation_without_rolling_back(self):
        real_grant = slots.Admission.grant
        held = []

        def observe(*args):
            grant = real_grant(*args)
            held.append(grant)
            return grant

        def reserve(*args):
            result = self.store(*args)
            held[0].lost.set()
            return result

        self.gateway.quota = quota.ValkeyQuota(reserve, self.counter, 12)
        with patch.object(slots.Admission, "grant", observe):
            self.assertEqual(self.post(self.gateway, stream=True), (503, "admission_unavailable"))
        event = self.event("admission_unavailable")
        self.assertTrue(event["admission_lost"])
        self.assertEqual(event["reserved"], {"input_tokens": 8, "output_tokens": 12})
        self.assertEqual(self.provider.calls, ["/v1/messages/count_tokens"])

    def test_renewal_excludes_another_replica_past_the_initial_lease(self):
        second = self.replica(slots.Admission(slots.AdmissionStore(**self.options), 400))
        self.provider.release.clear()
        self.provider.stream_wait = 24
        self.gateway.io_timeout = 24
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.post, self.gateway, stream=True, timeout=25)
            try:
                self.assertTrue(self.provider.started.wait(3))
                self.assertFalse(self.provider.release.wait(slots.LEASE_MS / 1000 + 1))
                self.assertEqual(self.post(second, "demo-other"), (503, "admission_timeout"))
                self.assertNotIn("reserved", self.event("admission_timeout"))
            finally:
                self.provider.release.set()
            self.assertEqual(first.result(), (200, None))
            self.assertFalse(self.event("completed")["admission_lost"])
        self.assertEqual(self.post(second, "demo-other"), (200, None))

    def test_disconnect_while_connecting_for_count_prevents_submission(self):
        real_connect = HTTPConnection.connect
        connected, resume = Event(), Event()

        def connect(client):
            real_connect(client)
            if client.port == self.provider.server_port:
                connected.set()
                resume.wait(4)

        evaluate = Mock(return_value=0)
        self.gateway.quota = quota.ValkeyQuota(evaluate, self.counter, 12)
        with patch.object(HTTPConnection, "connect", connect):
            try:
                with closing(self.send(self.gateway)) as client:
                    self.assertTrue(connected.wait(3))
                    client.sock.shutdown(socket.SHUT_WR)
            finally:
                resume.set()
            entry = self.event("client_disconnected")
            self.assertFalse(entry["admission_lost"])
            self.assertNotIn("reserved", entry)
        self.assertEqual(self.provider.calls, [])
        evaluate.assert_not_called()

    def test_malformed_event_after_first_chunk_releases_without_replay(self):
        second = self.replica(slots.Admission(slots.AdmissionStore(**self.options), 2000))
        self.provider.broken_stream = True
        with closing(self.send(self.gateway, stream=True)) as c, c.getresponse() as r:
            self.assertEqual(r.status, 200)
            self.assertIn(b"Hello ", r.readline())
            self.assertEqual(r.readline(), b"\n")
            error = r.readline()
            self.assertTrue(error.startswith(b"data: ") and error.endswith(b"\n"))
            self.assertEqual(json.loads(error[6:]), {"error": {"code": "provider_error"}})
            self.assertEqual(r.readline(), b"\n")
            self.assertEqual(r.read(), b"")
        self.assertFalse(self.event("provider_error")["admission_lost"])
        self.assertEqual(self.provider.calls, ["/v1/messages/count_tokens", route.CHAT])
        self.provider.broken_stream = False
        self.assertEqual(self.post(second, "demo-other", stream=True), (200, None))
        self.assertFalse(self.event("completed")["admission_lost"])

    def test_loss_while_connecting_for_count_blocks_all_provider_work(self):
        real_grant = slots.Admission.grant
        real_connect = HTTPConnection.connect
        held = []

        def observe(*args):
            grant = real_grant(*args)
            held.append(grant)
            return grant

        def connect(client):
            real_connect(client)
            if client.port == self.provider.server_port:
                held[-1].lost.set()

        evaluate = Mock(return_value=0)
        self.gateway.quota = quota.ValkeyQuota(evaluate, self.counter, 12)
        with patch.object(slots.Admission, "grant", observe), patch.object(HTTPConnection, "connect", connect):
            for stream in (False, True):
                self.assertEqual(self.post(self.gateway, stream=stream), (503, "admission_unavailable"))
                entry = self.event("admission_unavailable")
                self.assertTrue(entry["admission_lost"])
                self.assertNotIn("reserved", entry)
        self.assertEqual(self.provider.calls, [])
        evaluate.assert_not_called()

    def test_loss_while_connecting_for_generation_blocks_submission(self):
        real_grant = slots.Admission.grant
        real_connect = HTTPConnection.connect
        held = []

        def observe(*args):
            grant = real_grant(*args)
            held.append(grant)
            return grant

        def connect(client):
            real_connect(client)
            if client.port == self.provider.server_port and self.provider.counting.is_set():
                held[-1].lost.set()

        with patch.object(slots.Admission, "grant", observe), patch.object(HTTPConnection, "connect", connect):
            for stream in (False, True):
                self.provider.counting.clear()
                self.assertEqual(self.post(self.gateway, stream=stream), (503, "admission_unavailable"))
                entry = self.event("admission_unavailable")
                self.assertTrue(entry["admission_lost"])
                self.assertIn("reserved", entry)
        self.assertEqual(self.provider.calls, ["/v1/messages/count_tokens"] * 2)

    def test_uncertain_ticket_cleanup_preserves_refusal(self):
        with patch.object(self.store, "change", side_effect=OSError):
            self.assertEqual(self.post(self.gateway), (503, "admission_unavailable"))
        entry = self.event("admission_unavailable")
        self.assertTrue(entry["admission_lost"])
        self.assertNotIn("reserved", entry)
        self.assertFalse(self.provider.calls)

    def test_worker_failure_releases_grant(self):
        start = Thread.start

        def unavailable(worker):
            if worker.name == "model-grant":
                raise RuntimeError
            start(worker)

        with patch.object(Thread, "start", unavailable):
            self.assertEqual(self.post(self.gateway), (503, "admission_unavailable"))
        self.assertFalse(self.event("admission_unavailable")["admission_lost"])
        self.assertFalse(self.provider.calls)
        self.assertEqual(self.post(self.gateway), (200, None))

    def test_renewal_loss_in_flight_allows_existing_reply_only(self):
        change = self.store.change
        refresh = slots.Grant._refresh

        def observe(action, *args):
            if action == "renew" and self.provider.started.is_set():
                return slots.GONE
            return change(action, *args)

        def finish(grant):
            refresh(grant)
            if grant.lost.is_set():
                self.provider.release.set()

        with patch.object(slots, "RENEW_SECONDS", 0.05), patch.object(self.store, "change", observe), \
                patch.object(slots.Grant, "_refresh", finish):
            for stream in (False, True):
                self.provider.release.clear()
                self.provider.started.clear()
                self.assertEqual(self.post(self.gateway, stream=stream), (200, None))
                self.assertTrue(self.event("completed")["admission_lost"])
        self.assertEqual(self.provider.calls.count(route.CHAT), 2)

    def test_provider_errors_and_active_disconnect_release_for_other_replica(self):
        second = self.replica(slots.Admission(slots.AdmissionStore(**self.options), 2000))
        for stream in (False, True):
            self.provider.malformed = True
            self.assertEqual(self.post(self.gateway, stream=stream), (502, "provider_error"))
            self.assertFalse(self.event("provider_error")["admission_lost"])
            self.provider.malformed = False
            self.assertEqual(self.post(second, "demo-other"), (200, None))
            self.assertFalse(self.event("completed")["admission_lost"])
        self.provider.release.clear()
        try:
            self.provider.idle = True
            self.gateway.io_timeout = 0.4
            self.assertEqual(self.post(self.gateway), (504, "provider_timeout"))
            self.assertFalse(self.event("provider_timeout")["admission_lost"])
            with closing(self.send(self.gateway, stream=True)) as c, c.getresponse() as r:
                self.assertIn(b"provider_timeout", r.read())
            self.assertTrue(self.provider.disconnected.wait(2))
            self.assertFalse(self.event("provider_timeout")["admission_lost"])
            self.provider.disconnected.clear()
            self.gateway.io_timeout = 5
            with closing(self.send(self.gateway, stream=True)) as c, c.getresponse() as r:
                self.assertIn(b"Hello ", r.readline())
            self.assertTrue(self.provider.disconnected.wait(2))
            self.assertFalse(self.provider.disconnect_timeout.is_set())
            self.assertFalse(self.event("client_disconnected")["admission_lost"])
        finally:
            self.provider.release.set()
        self.provider.idle = False
        self.assertEqual(self.post(second, "demo-other"), (200, None))
        self.assertFalse(self.event("completed")["admission_lost"])

    def test_shutdown_waits_for_active_renewal_before_releasing(self):
        change = self.store.change
        renewing, finish = Event(), Event()
        operations = []

        def observe(action, *args):
            if action == "renew":
                renewing.set()
                finish.wait(4)
            operations.append(action)
            return change(action, *args)

        with patch.object(slots, "RENEW_SECONDS", 0.05), patch.object(self.store, "change", observe), \
                ThreadPoolExecutor(1) as pool:
            grant = self.admission.grant(self.target, lambda: False)
            grant.__enter__()
            try:
                self.assertTrue(renewing.wait(3))
                closing_grant = pool.submit(grant.close)
                self.assertTrue(grant.stop.wait(2))
                self.assertFalse(closing_grant.done())
            finally:
                finish.set()
            closing_grant.result(timeout=3)
        self.assertEqual(operations, ["join", "renew", "leave"])
        self.assertEqual(self.post(self.gateway), (200, None))

    def test_loss_during_count_prevents_reservation_and_generation(self):
        self.provider.count_ready.clear()
        evaluate = Mock(return_value=0)
        self.gateway.quota = quota.ValkeyQuota(evaluate, self.counter, 12)
        original = self.store.change

        def change(action, *args):
            if action == "renew" and self.provider.counting.is_set():
                return slots.GONE
            return original(action, *args)

        refresh = slots.Grant._refresh

        def observe(grant):
            refresh(grant)
            if grant.lost.is_set():
                self.provider.count_ready.set()

        with patch.object(slots, "RENEW_SECONDS", 0.05), patch.object(self.store, "change", change), \
                patch.object(slots.Grant, "_refresh", observe):
            self.assertEqual(self.post(self.gateway), (503, "admission_unavailable"))
        self.assertTrue(self.event("admission_unavailable")["admission_lost"])
        evaluate.assert_not_called()
        self.assertEqual(self.provider.calls, ["/v1/messages/count_tokens"])

    def test_refusals_return_the_slot_and_uncertain_release_does_not_replay(self):
        original = self.gateway.quota
        self.gateway.quota = quota.ValkeyQuota(lambda *args: 1, self.counter, 12)
        self.assertEqual(self.post(self.gateway), (429, "request_limit"))
        self.assertFalse(self.event("request_limit")["admission_lost"])
        self.gateway.quota = original
        self.provider.throttle = True
        self.assertEqual(self.post(self.gateway, stream=True), (429, "provider_rate_limited"))
        self.assertFalse(self.event("provider_rate_limited")["admission_lost"])
        self.provider.throttle = False
        change = self.store.change

        def uncertain(action, *args):
            result = change(action, *args)
            if action == "leave":
                raise OSError
            return result

        with patch.object(self.store, "change", uncertain):
            self.assertEqual(self.post(self.gateway), (200, None))
            self.assertTrue(self.event("completed")["admission_lost"])
        self.assertEqual(self.provider.calls.count(route.CHAT), 2)
