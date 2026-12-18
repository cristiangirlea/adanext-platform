"""Two independent clients share a single, private Valkey deployment slot."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading
import time
import unittest
from unittest.mock import Mock, patch

import model_store_test as stores
from modules.gateway.admin import model_admission as admission
from modules.gateway.admin.model_quota import RESERVE, WINDOW_SECONDS, registration_key


def route(app, deployment):
    return dict(company="acme", application=app, environment="test", alias="summary",
                provider="fixture", deployment=deployment)


def connected():
    return False


class DeadlineTest(unittest.TestCase):
    def attempt(self, *, action, failure, finish, expected, cleanup_failure=False):
        store = Mock(spec=admission.AdmissionStore, timeout=5)
        gate = admission.Admission(store, 700)
        now = 0.0
        calls = []

        def advance(seconds):
            nonlocal now
            now += seconds

        def exchange(operation, ticket, wait_ms, timeout):
            nonlocal now
            calls.append((operation, ticket, timeout))
            self.assertEqual(wait_ms, 700)
            if operation == "leave":
                if cleanup_failure:
                    raise TimeoutError
                return admission.REMOVED
            if operation == "join" and action == "poll":
                return admission.QUEUED
            self.assertEqual(operation, action)
            self.assertAlmostEqual(timeout, 0.7 - now)
            now = finish
            raise failure

        store.change.side_effect = exchange
        with patch.object(admission, "time") as clock:
            clock.monotonic.side_effect = lambda: now
            clock.sleep.side_effect = advance
            with self.assertRaises(expected) as caught:
                gate.acquire(route("notes", "deadline"), connected)
        self.assertIs(type(caught.exception), expected)
        self.assertEqual([op for op, _, _ in calls],
                         ["join", "poll", "leave"] if action == "poll" else ["join", "leave"])
        self.assertTrue(all(ticket == calls[0][1] for _, ticket, _ in calls))
        self.assertEqual(calls[-1][2], admission.CLEANUP_SECONDS)
        return caught.exception

    def test_expiry_during_store_io_cleans_up_without_retry(self):
        for action in ("join", "poll"):
            for finish in (0.7, 0.75):
                with self.subTest(action=action, finish=finish):
                    self.attempt(action=action, failure=TimeoutError, finish=finish,
                                 expected=admission.WaitExpired)

    def test_store_failure_stays_distinct_from_wait_expiry(self):
        for failure, finish in ((TimeoutError, 0.69), (ConnectionError, 0.71), (ValueError, 0.71)):
            with self.subTest(failure=failure):
                self.attempt(action="poll", failure=failure, finish=finish, expected=admission.AdmissionError)

    def test_shorter_store_timeout_caps_the_poll(self):
        store = Mock(spec=admission.AdmissionStore, timeout=0.2)
        gate = admission.Admission(store, 700)
        with patch.object(admission, "time") as clock:
            clock.monotonic.return_value = 0.0

            def exchange(operation, ticket, wait_ms, timeout):
                if operation == "join":
                    return admission.QUEUED
                if operation == "poll":
                    clock.monotonic.return_value = 0.3
                    raise TimeoutError
                return admission.REMOVED

            store.change.side_effect = exchange
            with self.assertRaises(admission.AdmissionError) as caught:
                gate.acquire(route("notes", "short-store-timeout"), connected)
        self.assertIs(type(caught.exception), admission.AdmissionError)
        ticket = store.change.call_args_list[0].args[1]
        self.assertEqual([call.args for call in store.change.call_args_list], [
            ("join", ticket, 700, 0.2), ("poll", ticket, 700, 0.2), ("leave", ticket, 700, 0.2),
        ])

    def test_cleanup_timeout_preserves_wait_expiry(self):
        error = self.attempt(action="poll", failure=TimeoutError, finish=0.71,
                             expected=admission.WaitExpired, cleanup_failure=True)
        self.assertTrue(any("cleanup" in note for note in error.__notes__))


class AdmissionTest(stores.StoreFixture):
    @classmethod
    def setUpClass(cls):
        options = cls.start_store()
        cls.first = admission.AdmissionStore(**options)
        cls.second = admission.AdmissionStore(**options)

    def setUp(self):
        self.a = route("notes", self._testMethodName)
        self.b = route("reports", self._testMethodName)
        self.left = admission.Admission(self.first, 10000)
        self.right = admission.Admission(self.second, 10000)

    def join(self, store, row, expected=admission.QUEUED, wait=10000):
        ticket = admission.Ticket.create(row)
        self.assertEqual(store.change("join", ticket, wait, 5), expected)
        return ticket

    def poll(self, store, ticket, expected):
        self.assertEqual(store.change("poll", ticket, 10000, 5), expected)

    def test_fifo_and_application_rotation(self):
        key = registration_key(self.a)
        self.assertEqual(self.first(RESERVE, 1, key, 2, 20, 10, WINDOW_SECONDS), 0)
        active = self.left.acquire(self.a, connected)
        a1 = self.join(self.first, self.a)
        a2 = self.join(self.second, dict(self.a, alias="draft"))
        b1 = self.join(self.second, self.b)
        b2 = self.join(self.first, self.b)
        self.poll(self.first, b1, admission.QUEUED)
        self.assertTrue(self.left.release(active))
        self.poll(self.first, a1, admission.QUEUED)
        self.poll(self.second, b2, admission.QUEUED)
        for ticket in (b1, a1, b2, a2):
            self.poll(self.second, ticket, admission.GRANTED)
            self.assertTrue(self.right.release(ticket))
        self.assertEqual(self.second(RESERVE, 1, key, 2, 20, 10, WINDOW_SECONDS), 0)
        self.assertEqual(self.first(RESERVE, 1, key, 2, 20, 10, WINDOW_SECONDS), 1)

    def test_two_clients_never_share_a_grant_and_other_deployments_are_independent(self):
        barrier = threading.Barrier(2)
        tickets = [admission.Ticket.create(row) for row in (self.a, self.b)]

        def submit(pair):
            store, ticket = pair
            barrier.wait(timeout=3)
            return store.change("join", ticket, 10000, 5)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(submit, zip((self.first, self.second), tickets)))
        self.assertCountEqual(outcomes, [admission.GRANTED, admission.QUEUED])
        other = self.right.acquire(dict(self.b, deployment="different"), connected)
        self.assertTrue(self.right.release(other))
        other = self.left.acquire(dict(self.a, provider="different"), connected)
        self.assertTrue(self.left.release(other))
        winner = tickets[outcomes.index(admission.GRANTED)]
        queued = tickets[outcomes.index(admission.QUEUED)]
        self.assertFalse(self.left.release(replace(winner, registration=queued.registration)))
        self.poll(self.second, queued, admission.QUEUED)
        self.assertTrue(self.left.release(winner))
        self.poll(self.second, queued, admission.GRANTED)
        self.assertFalse(self.left.release(winner))
        self.right.renew(queued)
        self.assertTrue(self.right.release(queued))

    def test_same_registration_cannot_renew_or_release_another_ticket(self):
        original = self.left.acquire(self.a, connected)
        second = self.join(self.second, self.a)
        unrelated = admission.Ticket.create(self.a)
        for ticket in (second, unrelated):
            with self.assertRaises(admission.AdmissionError):
                self.right.renew(ticket)
        self.assertFalse(self.right.release(unrelated))
        self.poll(self.second, second, admission.QUEUED)
        self.assertTrue(self.left.release(original))
        self.poll(self.second, second, admission.GRANTED)
        self.assertFalse(self.left.release(original))
        with self.assertRaises(admission.AdmissionError):
            self.left.renew(original)
        self.right.renew(second)
        self.assertTrue(self.right.release(second))

    def test_cancel_deadline_and_abandoned_waiter(self):
        active = self.left.acquire(self.a, connected)
        with self.assertRaises(admission.Cancelled):
            self.right.acquire(self.b, lambda: True)
        with self.assertRaises(admission.Cancelled):
            self.right.acquire(self.b, iter([False, True]).__next__)
        with self.assertRaises(admission.WaitExpired):
            admission.Admission(self.second, 700).acquire(self.b, connected)
        expired = self.join(self.first, self.b, wait=100)
        time.sleep(0.35)
        self.assertTrue(self.left.release(active))
        self.poll(self.second, expired, admission.GONE)
        owner = self.left.acquire(self.a, connected)
        self.assertTrue(self.left.release(owner))

    def test_public_acquire_waits_then_returns_the_grant(self):
        owner = self.left.acquire(self.a, connected)
        polling = threading.Event()
        checks = []

        def observe():
            checks.append(True)
            if len(checks) > 1:
                polling.set()
            return False

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.right.acquire, self.b, observe)
            try:
                self.assertTrue(polling.wait(3))
                self.assertFalse(future.done())
            finally:
                self.assertTrue(self.left.release(owner))
            successor = future.result(timeout=3)
            self.assertTrue(self.right.release(successor))

    def test_cancellation_after_grant_drops_the_ticket(self):
        with self.assertRaises(admission.Cancelled):
            self.left.acquire(self.a, iter([False, True]).__next__)
        next_owner = self.join(self.second, self.b, admission.GRANTED)
        self.assertTrue(self.right.release(next_owner))

    def test_bounded_queue_and_room_after_cancellation(self):
        owner = self.left.acquire(self.a, connected)
        waiting = [self.join(self.first, self.b) for _ in range(4)]
        with self.assertRaises(admission.QueueFull):
            self.left.acquire(self.b, connected)
        for i in range(28):
            waiting.append(self.join(self.second, dict(self.a, application=f"app-{i}")))
        with self.assertRaises(admission.QueueFull):
            self.right.acquire(self.a, connected)
        self.assertTrue(self.left.release(waiting.pop()))
        self.join(self.second, self.a)
        self.assertTrue(self.left.release(owner))

    def test_renewal_expiry_and_stale_release(self):
        old = self.left.acquire(self.a, connected)
        # Renew frequently over more than the original lease. The store and
        # test runner can have different clocks, especially on a VM.
        end = time.monotonic() + 16
        while time.monotonic() < end:
            time.sleep(1)
            self.left.renew(old)
        probe = self.join(self.second, self.b)
        time.sleep(3)
        self.poll(self.second, probe, admission.QUEUED)
        self.assertTrue(self.right.release(probe))
        # Stop renewing. Fresh tickets have shorter lifetimes than a lease.
        end = time.monotonic() + 25
        while True:
            waiting = admission.Ticket.create(self.b)
            result = self.second.change("join", waiting, 10000, 5)
            if result == admission.GRANTED:
                break
            self.assertEqual(result, admission.QUEUED)
            self.assertTrue(self.right.release(waiting))
            self.assertLess(time.monotonic(), end)
            time.sleep(0.5)
        self.right.renew(waiting)
        self.assertFalse(self.left.release(old))
        with self.assertRaises(admission.AdmissionError):
            self.left.renew(old)
        self.join(self.first, self.a)
        self.assertTrue(self.right.release(waiting))

    def test_reject_invalid_bounds_and_operations(self):
        ticket = admission.Ticket.create(self.a)
        for invalid in [True, -1, 0, 10001, 1.5]:
            with self.assertRaises(ValueError):
                admission.Admission(self.first, invalid)
        for changed in [replace(ticket, deployment="other"), replace(ticket, registration="notes"),
                        replace(ticket, nonce="other")]:
            with self.assertRaises(ValueError):
                self.second.change("join", changed, 100, 1)
        for args in [("other", ticket, 100, 1), ("join", ticket, 0, 1), ("poll", ticket, 100, 0)]:
            with self.assertRaises(ValueError):
                self.second.change(*args)
