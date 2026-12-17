"""Default suite for timed key snapshots. The signed acceptance runs separately."""
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from model_identity_test import AUDIENCE, CLAIMS, ISSUER, TEST
import model_route_test as chat
from modules.gateway.admin.model_identity import WorkloadBindings
from modules.gateway.admin.model_keys import SigningKeys
from modules.gateway.admin.model_quota import ValkeyQuota


def synthetic_verifier(keys):
    accepted = {entry["kid"] for entry in keys}
    return lambda value: CLAIMS if value in accepted else None


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()), "keys.json")
        self.now = 10000
        self.ticks = 50
        self.keys = SigningKeys(self.path, ISSUER, synthetic_verifier,
                                clock=lambda: self.now, ticks=lambda: self.ticks)
        self.publish("first")

    def publish(self, *names, **changes):
        snapshot = dict(issuer=ISSUER, refreshed_at=self.now, keys=[{"kid": name} for name in names])
        self.path.write_text(json.dumps(snapshot | changes), encoding="utf-8")

    def test_configuration_and_failed_build(self):
        for issuer, build in (("", synthetic_verifier), (ISSUER, None)):
            with self.assertRaises(ValueError):
                SigningKeys(self.path, issuer, build)
        bad = SigningKeys(self.path, ISSUER, lambda _: None, clock=lambda: self.now)
        self.assertFalse(bad.refresh())
        self.assertFalse(bad.ready())

    def test_overlap_retirement_and_no_request_refresh(self):
        self.assertFalse(self.keys.ready())
        self.assertTrue(self.keys.refresh())
        self.assertTrue(self.keys.ready())
        self.now += 300
        self.publish("first", "second")
        with patch.object(Path, "open", side_effect=AssertionError("request read the snapshot")) as opened:
            self.assertEqual(self.keys("first"), CLAIMS)
            self.assertIsNone(self.keys("second"))
            opened.assert_not_called()
        self.assertTrue(self.keys.refresh())
        self.assertEqual(self.keys("first"), CLAIMS)
        self.assertEqual(self.keys("second"), CLAIMS)
        self.now += 300
        self.publish("second")
        self.assertTrue(self.keys.refresh())
        self.assertIsNone(self.keys("first"))
        self.path.unlink()
        self.assertFalse(self.keys.refresh())
        self.assertEqual(self.keys("second"), CLAIMS)

    def test_missing_invalid_or_superseded_snapshot_never_replaces_valid_keys(self):
        self.assertTrue(self.keys.refresh())
        self.now += 100
        for changes in (dict(issuer="other"), dict(keys=[]), dict(keys="bad"),
                        dict(refreshed_at=self.now + 1), dict(refreshed_at=True),
                        dict(refreshed_at=self.now - 101), dict(refreshed_at=self.now - 100)):
            self.publish("next", **changes)
            self.assertFalse(self.keys.refresh())
        duplicate = ('{"issuer":"' + ISSUER + '","keys":[],"keys":[{"kid":"next"}],'
                     '"refreshed_at":10100}').encode()
        oversized = json.dumps(dict(issuer=ISSUER, keys=[{"kid": "next"}], refreshed_at=10100)).encode()
        for raw in (b"partial", duplicate, b"\xff", oversized.ljust(262145)):
            self.path.write_bytes(raw)
            self.assertFalse(self.keys.refresh())
        self.assertIsNone(self.keys("next"))
        self.assertEqual(self.keys("first"), CLAIMS)

    def test_stale_at_startup_and_no_extension_on_repeated_reads(self):
        self.now += 900
        self.assertFalse(self.keys.refresh())
        self.assertFalse(self.keys.ready())
        self.publish("new", refreshed_at=self.now - 800)
        self.assertTrue(self.keys.refresh())
        self.now += 99
        self.ticks += 99
        self.keys.refresh()
        self.assertEqual(self.keys("new"), CLAIMS)
        self.ticks += 1
        self.assertFalse(self.keys.ready())
        with self.assertRaises(RuntimeError):
            self.keys("new")
        self.now += 1
        self.publish("fresh")
        self.assertTrue(self.keys.refresh())
        self.assertEqual(self.keys("fresh"), CLAIMS)

    def test_clock_rollback_cannot_resurrect_stale_keys(self):
        self.keys.refresh()
        self.now += 900
        self.assertFalse(self.keys.ready())
        self.now -= 1
        self.assertFalse(self.keys.ready())
        self.assertFalse(self.keys.refresh())
        self.assertFalse(self.keys.ready())

    def test_reload_does_not_block_requests_or_publish_a_partial_verifier(self):
        started = threading.Event()
        release = threading.Event()

        def build(entries):
            if entries[0]["kid"] == "second":
                started.set()
                release.wait(5)
                raise ValueError("invalid signing key")
            return synthetic_verifier(entries)

        keys = SigningKeys(self.path, ISSUER, build, clock=lambda: self.now)
        self.assertTrue(keys.refresh())
        self.now += 1
        self.publish("second")
        worker = threading.Thread(target=keys.refresh)
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            self.assertEqual(keys("first"), CLAIMS)
            self.assertIsNone(keys("second"))
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(keys("first"), CLAIMS)

    def test_newest_successful_refresh_wins_when_an_older_build_finishes_last(self):
        started = threading.Event()
        release = threading.Event()
        results = []

        def build(entries):
            if entries[0]["kid"] == "first":
                started.set()
                release.wait(5)
            return synthetic_verifier(entries)

        keys = SigningKeys(self.path, ISSUER, build, clock=lambda: self.now, ticks=lambda: self.ticks)
        worker = threading.Thread(target=lambda: results.append(keys.refresh()))
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            self.now += 100
            self.ticks += 100
            self.publish("second")
            self.assertTrue(keys.refresh())
        finally:
            release.set()
            worker.join(3)
        self.assertEqual(results, [False])
        self.ticks += 899
        self.assertIsNone(keys("first"))
        self.assertEqual(keys("second"), CLAIMS)
        self.ticks += 1
        self.assertFalse(keys.ready())

    def test_snapshot_expiring_during_validation_cannot_renew_coverage(self):
        def build(entries):
            if entries[0]["kid"] == "second":
                self.now += 900
            return synthetic_verifier(entries)

        keys = SigningKeys(self.path, ISSUER, build, clock=lambda: self.now)
        self.assertTrue(keys.refresh())
        self.now += 1
        self.publish("second")
        self.assertFalse(keys.refresh())
        self.assertFalse(keys.ready())
        with self.assertRaises(RuntimeError):
            keys("second")

    def test_timer_initial_load_recovery_and_shutdown(self):
        self.path.unlink()
        loaded = threading.Event()

        def build(entries):
            loaded.set()
            return synthetic_verifier(entries)

        keys = SigningKeys(self.path, ISSUER, build, clock=lambda: self.now)
        with keys.refreshing(interval=0.05):
            self.assertFalse(keys.ready())
            self.publish("first")
            self.assertTrue(loaded.wait(3))
        self.assertTrue(keys.ready())
        loaded.clear()
        self.now += 1
        self.publish("second")
        self.assertFalse(loaded.wait(0.2))
        self.assertIsNone(keys("second"))
        with self.assertRaises(ValueError):
            with keys.refreshing(interval=0):
                self.fail("unexpected start")

    def test_unavailable_and_unknown_identity_stop_before_reservation(self):
        book = chat.Registry(chat.load_toml(Path(chat.ROOT, "config", "registry.example.toml")))
        auth = WorkloadBindings(book, [TEST], verify=self.keys, issuer=ISSUER, audience=AUDIENCE)
        calls = []
        quota = ValkeyQuota(lambda *a: calls.append(a) or 1, lambda *_: 3, 10)
        server = chat.route.LocalRoute(book, auth, {"fixture": 1}, quota=quota)
        self.gateway = self.enterContext(chat.serving(server))
        self.assertEqual(chat.ModelRouteTest.post(self, caller="first")[0], 503)
        self.keys.refresh()
        self.assertEqual(chat.ModelRouteTest.post(self, caller="unknown")[0], 401)
        self.assertEqual(calls, [])
        self.assertEqual(chat.ModelRouteTest.post(self, caller="first")[0], 429)
        self.assertEqual(len(calls), 1)
        self.now += 900
        self.assertEqual(chat.ModelRouteTest.post(self, caller="first")[0], 503)
        self.assertEqual(len(calls), 1)
