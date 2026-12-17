"""Exercise the publisher over HTTPS using an ephemeral loopback realm."""
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import ssl
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from backend_mtls_test import Certs
from model_route_test import serving
from modules.gateway.admin import model_publisher as publisher
from modules.gateway.admin.model_keys import SigningKeys


FIRST = dict(kid="first", kty="RSA", use="sig", alg="RS256", n="demo", e="AQAB")
SECOND = dict(FIRST, kid="second")


class Realm(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        fixture = self.server
        fixture.requests.append((self.path, self.headers))
        if fixture.delay:
            fixture.received.set()
            fixture.release.wait(6)
            fixture.responding.set()
        self.send_response(fixture.status)
        if fixture.status == 302:
            self.send_header("Location", "/other")
        self.send_header("Content-Type", fixture.media)
        self.send_header("Content-Length", str(len(fixture.body) + fixture.extra))
        try:
            self.end_headers()
            self.wfile.write(fixture.body)
        except ConnectionError:
            if not fixture.delay:
                raise
            # Only the delayed fixture expects its client to have timed out.


class PublisherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        files = Certs(temp.name)
        for label in ("realm", "other"):
            files.openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                          "-nodes", "-days", "1", "-subj", "/CN=fixture", "-addext", "subjectAltName=IP:127.0.0.1",
                          "-keyout", label + ".key", "-out", label + ".crt")
        cls.ca = Path(files.path("realm.crt"))
        cls.other = Path(files.path("other.crt"))
        cls.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.tls.load_cert_chain(cls.ca, files.path("realm.key"))

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "keys.json"
        server = ThreadingHTTPServer(("127.0.0.1", 0), Realm)
        server.socket = self.tls.wrap_socket(server.socket, server_side=True)
        self.server = self.enterContext(serving(server))
        self.issuer = f"https://127.0.0.1:{server.server_port}/realms/test"
        server.status = 200
        server.requests = []
        server.body = json.dumps({"keys": [FIRST]}).encode()
        server.media = "application/json"
        server.extra = 0
        server.delay = False
        server.received = threading.Event()
        server.responding = threading.Event()
        server.release = threading.Event()
        self.addCleanup(server.release.set)
        self.validate = Mock()
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def refresh(self):
        return publisher.refresh(self.issuer, self.ca, self.folder, self.validate)

    def test_https_fixed_endpoint_and_only_selected_public_fields(self):
        self.server.body = json.dumps({"keys": [dict(FIRST, x5c=["fixture"], key_ops=["verify"]),
                                                SECOND, dict(FIRST, use="enc", alg="RSA-OAEP"),
                                                dict(FIRST, kty="EC", alg="ES256"), dict(FIRST, alg="RS512")]}).encode()
        self.server.media = "application/jwk-set+json"
        self.assertTrue(self.refresh())
        path, headers = self.server.requests[0]
        self.assertEqual(path, "/realms/test/protocol/openid-connect/certs")
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("Cookie", headers)
        self.validate.assert_called_once_with([FIRST, SECOND])
        data = json.loads(self.path.read_bytes())
        self.assertEqual(set(data), {"issuer", "refreshed_at", "keys"})
        self.assertEqual(data["issuer"], self.issuer)
        self.assertEqual(data["keys"], [FIRST, SECOND])
        self.assertIs(type(data["refreshed_at"]), int)
        self.assertNotIn("fixture", self.output.getvalue())

    def test_unavailable_invalid_and_untrusted_responses_leave_snapshot_unchanged(self):
        publisher.publish(self.folder, self.issuer, [SECOND], 10)
        before = self.path.read_bytes()
        self.assertFalse(publisher.refresh(self.issuer, self.other, self.folder, self.validate))
        mismatch = self.issuer.replace("127.0.0.1", "localhost")
        self.assertFalse(publisher.refresh(mismatch, self.ca, self.folder, self.validate))
        self.assertFalse(self.server.requests)
        self.assertEqual(self.path.read_bytes(), before)
        duplicate = b'{"keys":' + json.dumps([FIRST]).encode() + b',"keys":' + json.dumps([SECOND]).encode() + b'}'
        for status, media, body, extra in [
            (302, "application/json", b"{}", 0), (503, "application/json", b"{}", 0),
            (200, "text/plain", self.server.body, 0), (200, "application/json", self.server.body, 1),
            (200, "application/json", self.server.body + b" " * publisher.MAX_BYTES, 0),
            (200, "application/json", b"fixture-invalid", 0),
            (200, "application/json", duplicate, 0),
        ]:
            self.server.status, self.server.media = status, media
            self.server.body, self.server.extra = body, extra
            count = len(self.server.requests)
            self.assertFalse(self.refresh())
            self.assertEqual(len(self.server.requests), count + 1)
            self.assertEqual(self.path.read_bytes(), before)
        self.validate.assert_not_called()
        self.assertNotIn("fixture", self.errors.getvalue())
        self.assertNotIn(self.issuer, self.errors.getvalue())

    def test_malformed_or_rejected_set_cannot_publish(self):
        for entries in [None, [], [None], [dict(FIRST, use="enc")], [FIRST, {}],
                        [FIRST, dict(SECOND, key_ops=["sign"])], [dict(FIRST, other="fixture")],
                        [dict(FIRST, e="")], [dict(FIRST, use="other")], [dict(FIRST, alg="other")]]:
            self.server.body = json.dumps({"keys": entries}).encode()
            self.assertFalse(self.refresh())
        self.server.body = json.dumps({"keys": [FIRST]}).encode()
        self.validate.side_effect = ValueError("fixture")
        self.assertFalse(self.refresh())
        self.assertFalse(self.path.exists())
        self.assertNotIn("fixture", self.errors.getvalue())

    def test_inconsistent_signing_metadata_cannot_publish_a_partial_set(self):
        publisher.publish(self.folder, self.issuer, [SECOND], 10)
        before = self.path.read_bytes()
        for changes in (dict(kty="EC"), dict(kty="OKP"), dict(use="enc")):
            self.server.body = json.dumps({"keys": [FIRST, SECOND | changes]}).encode()
            self.assertFalse(self.refresh())
            self.assertEqual(self.path.read_bytes(), before)

    def test_other_rsa_signing_metadata_is_validated_before_filtering(self):
        publisher.publish(self.folder, self.issuer, [SECOND], 10)
        before = self.path.read_bytes()
        alternative = dict(SECOND, alg="RS512")
        for entry in [{k: v for k, v in alternative.items() if k != "kid"},
                      dict(alternative, key_ops=["sign"]), dict(alternative, extra=True)]:
            self.server.body = json.dumps({"keys": [FIRST, entry]}).encode()
            self.assertFalse(self.refresh())
            self.assertEqual(self.path.read_bytes(), before)

    def test_socket_timeout_preserves_snapshot(self):
        publisher.publish(self.folder, self.issuer, [FIRST], 10)
        before = self.path.read_bytes()
        self.server.delay = True
        with patch.object(publisher, "TIMEOUT", 0.5):
            with self.assertRaises(TimeoutError):
                publisher.fetch(publisher.endpoint(self.issuer), self.ca)
            self.assertTrue(self.server.received.is_set())
            self.server.received.clear()
            self.assertFalse(self.refresh())
        self.assertTrue(self.server.received.is_set())
        self.assertFalse(self.server.responding.is_set())
        self.server.release.set()
        self.assertTrue(self.server.responding.wait(2))
        self.assertEqual(self.path.read_bytes(), before)

    def test_interrupted_one_shot_is_not_a_success(self):
        publisher.publish(self.folder, self.issuer, [FIRST], 10)
        before = self.path.read_bytes()
        args = ["publisher", self.issuer, str(self.ca), str(self.folder)]
        with patch.dict(sys.modules, {"modules.gateway.admin.model_verifier": Mock()}), \
                patch.object(sys, "argv", args), patch.object(Path, "replace", side_effect=KeyboardInterrupt):
            self.assertEqual(publisher.main(), 130)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_late_result_does_not_replace_a_good_snapshot(self):
        publisher.publish(self.folder, self.issuer, [SECOND], 10)
        before = self.path.read_bytes()
        clock = Mock()
        clock.time.return_value = 20
        clock.monotonic.side_effect = [0, 6]
        with patch.object(publisher, "time", clock):
            self.assertFalse(self.refresh())
        self.assertEqual(self.path.read_bytes(), before)

    def test_expiry_and_recovery_without_request_time_fetches(self):
        now = 10000
        consumer = SigningKeys(self.path, self.issuer, lambda keys: lambda kid: kid in [k["kid"] for k in keys],
                               clock=lambda: now)
        publisher.publish(self.folder, self.issuer, [FIRST], now)
        self.assertTrue(consumer.refresh())
        now += 900
        self.server.status = 503
        self.assertFalse(self.refresh())
        self.assertFalse(consumer.ready())
        self.server.status = 200
        self.assertTrue(self.refresh())
        now = json.loads(self.path.read_bytes())["refreshed_at"]
        self.assertTrue(consumer.refresh())
        self.assertTrue(consumer("first"))
        self.assertFalse(consumer("unknown"))
        self.assertEqual(len(self.server.requests), 2)

    def test_preserve_other_issuer_or_newer_file_and_cleanup_failed_replacement(self):
        publisher.publish(self.folder, self.issuer, [FIRST], 20)
        before = self.path.read_bytes()
        for issuer, timestamp in [(self.issuer, 20), (self.issuer, 10), (self.issuer + "2", 30)]:
            with self.assertRaises(ValueError):
                publisher.publish(self.folder, issuer, [SECOND], timestamp)
        with patch.object(Path, "replace", side_effect=OSError()):
            self.assertFalse(self.refresh())
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_issuer_or_settings(self):
        for issuer in ["http://example.invalid/realms/model", "https://example.invalid/",
                       "https://example.invalid:0/realms/test", self.issuer + "/other",
                       self.issuer + "?query", "https://user@example.invalid/realms/test"]:
            with self.assertRaises(ValueError):
                publisher.endpoint(issuer)
        with patch.object(sys, "argv", ["publisher"]):
            self.assertEqual(publisher.main(), 2)
        with patch.dict(sys.modules, {"modules.gateway.admin.model_verifier": Mock()}):
            with patch.object(sys, "argv", ["publisher", self.issuer, str(self.path), str(self.folder)]):
                self.assertEqual(publisher.main(), 2)
        self.assertFalse(self.server.requests)

    def test_watch_retries_after_failure_and_handles_interrupt(self):
        args = ["publisher", self.issuer, str(self.ca), str(self.folder), "--watch"]
        self.server.status = 503
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise KeyboardInterrupt
            self.server.status = 200

        with patch.dict(sys.modules, {"modules.gateway.admin.model_verifier": Mock()}), \
                patch.object(sys, "argv", args), patch.object(publisher.time, "sleep", wait):
            self.assertEqual(publisher.main(), 0)
        self.assertEqual(waits, [300, 300])
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(json.loads(self.path.read_bytes())["keys"], [FIRST])
