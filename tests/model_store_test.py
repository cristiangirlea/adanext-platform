"""An ephemeral mutual TLS peer exercises the quota client's wire contract."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shutil
import socket
import socketserver
import ssl
import tempfile
import threading
import time
import unittest

from backend_mtls_test import Certs
import model_quota_test
import model_route_test as chat
from modules.gateway.admin import model_quota as quota
from modules.gateway.admin.model_store import QuotaStore


NAME = "store.example.invalid"


def certificates(folder):
    files = Certs(folder)
    # A test VM can resync backwards while running. Give only the temporary
    # fixture certificates a small validity margin, including the two roots.
    start = time.strftime("%Y%m%d%H%M%SZ", time.gmtime(time.time() - 300))
    Path(folder, "index").touch()
    Path(folder, "serial").write_text("1000\n", encoding="ascii")
    Path(folder, "ca.cnf").write_text("""
[ca]
default_ca = fixture
[fixture]
database = index
new_certs_dir = .
serial = serial
default_md = sha256
default_days = 1
policy = names
[names]
commonName = supplied
[root]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign
subjectKeyIdentifier = hash
[store]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:store.example.invalid
authorityKeyIdentifier = keyid:always
[client]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = clientAuth
authorityKeyIdentifier = keyid:always
""", encoding="ascii")

    def issue(name, usage, issuer=None):
        files.openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                      "-keyout", name + ".key", "-out", name + ".csr", "-subj", "/CN=" + name)
        signer = ["-cert", issuer + ".crt"] if issuer else ["-selfsign"]
        files.openssl("ca", "-batch", "-config", "ca.cnf", "-startdate", start, "-extensions", usage,
                      "-keyfile", (issuer or name) + ".key", *signer, "-in", name + ".csr",
                      "-notext", "-out", name + ".crt")

    issue("ca", "root")
    issue("other", "root")
    issue("store", "store", "ca")
    issue("client", "client", "ca")
    issue("foreign", "client", "other")
    return files


class Peer(socketserver.BaseRequestHandler):
    def handle(self):
        peer = self.server
        peer.connections += 1
        self.request.settimeout(3)
        if peer.reply == "handshake":
            peer.release.wait(5)
            return
        if peer.reply == "split":
            peer.release.wait(0.65)
        try:
            with peer.context.wrap_socket(self.request, server_side=True) as conn:
                with conn.makefile("rb") as source:
                    header = source.readline()
                    if not header:
                        return
                    parts = []
                    for _ in range(int(header.removeprefix(b"*"))):
                        size = int(source.readline().removeprefix(b"$"))
                        parts.append(source.read(size))
                        if source.read(2) != b"\r\n":
                            return
                    peer.requests.append(parts)
                if peer.reply == "slow":
                    for byte in b":0\r\n":
                        conn.sendall(bytes([byte]))
                        peer.release.wait(0.25)
                elif peer.reply == "split":
                    peer.release.wait(0.65)
                    conn.sendall(b":0\r\n")
                elif peer.reply:
                    conn.sendall(peer.reply)
        except OSError:
            # Expected for rejected certificates and clients that time out.
            return


class StoreTest(unittest.TestCase):
    local_provider = chat.ModelRouteTest.local_provider
    post = chat.ModelRouteTest.post

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.files = certificates(folder.name)

    def setUp(self):
        chat.ModelRouteTest.setUp(self)
        peer = socketserver.ThreadingTCPServer((chat.route.LOOPBACK, 0), Peer)
        peer.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        peer.context.load_cert_chain(self.files.path("store.crt"), self.files.path("store.key"))
        peer.context.load_verify_locations(self.files.path("ca.crt"))
        peer.context.verify_mode = ssl.CERT_REQUIRED
        peer.connections = 0
        peer.requests = []
        peer.release = threading.Event()
        peer.reply = b":0\r\n"
        self.peer = self.enterContext(chat.serving(peer))
        self.addCleanup(peer.release.set)
        self.options = dict(address=chat.route.LOOPBACK, port=peer.server_address[1], server_name=NAME,
                            ca_file=self.files.path("ca.crt"), cert_file=self.files.path("client.crt"),
                            key_file=self.files.path("client.key"))
        self.configure()

    def configure(self, **overrides):
        store = QuotaStore(**(self.options | overrides))
        self.gateway.quota = quota.ValkeyQuota(store, lambda *args: 8, 12)
        return store

    def test_probe_only_accepts_pong_and_never_reserves(self):
        store = self.configure()
        self.peer.reply = b"+PONG\r\n"
        store.ping()
        self.peer.reply = b":0\r\n"
        with self.assertRaises(ValueError):
            store.ping()
        self.assertEqual(self.peer.requests, [[b"PING"], [b"PING"]])

    def test_one_reservation_and_only_counts_and_registration_digest(self):
        self.assertEqual(self.post()[0], 200)
        request, = self.peer.requests
        self.assertEqual(request[:3], [b"EVAL", quota.RESERVE.encode(), b"1"])
        self.assertRegex(request[3], rb"^model-quota:v1:[0-9a-f]{64}$")
        self.assertEqual(request[4:], [b"30", b"12000", b"20", b"60"])
        self.assertEqual(len(self.provider.calls), 1)

    def test_store_decisions(self):
        for result, code in ((b":1\r\n", "request_limit"), (b":2\r\n", "token_limit")):
            self.peer.reply = result
            self.assertEqual(self.post(), (429, {"error": {"code": code}}))
        self.assertFalse(self.provider.calls)

    def unavailable(self):
        self.assertEqual(self.post(), (503, {"error": {"code": "quota_unavailable"}}))
        self.assertFalse(self.provider.calls)

    def test_lost_partial_invalid_and_error_replies_never_retry(self):
        for i, reply in enumerate((b"", b":0\r", b":0\n", b":3\r\n", b":-1\r\n",
                                   b"+OK\r\n", b"-ERR private diagnostic\r\n"), 1):
            self.peer.reply = reply
            self.unavailable()
            self.assertEqual(len(self.peer.requests), i)
            self.assertEqual(self.peer.connections, i)

    def test_deadline_covers_handshake_and_trickled_reply(self):
        self.configure(timeout=0.4)
        for reply in ("handshake", "slow"):
            self.peer.reply = reply
            start = time.monotonic()
            self.unavailable()
            self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(len(self.peer.requests), 1)
        self.assertEqual(self.peer.connections, 2)

    def test_a_successful_handshake_does_not_restart_the_budget(self):
        self.configure(timeout=1)
        self.peer.reply = "split"
        self.unavailable()
        self.assertEqual(self.peer.connections, 1)
        self.assertEqual(len(self.peer.requests), 1)

    def test_both_ends_verify_the_peer(self):
        for options in (dict(server_name="other.example.invalid"), dict(ca_file=self.files.path("other.crt")),
                        dict(cert_file=self.files.path("foreign.crt"), key_file=self.files.path("foreign.key"))):
            self.configure(**options)
            self.unavailable()
        self.assertEqual(self.peer.connections, 3)
        self.assertFalse(self.peer.requests)

    def test_invalid_configuration_stops_before_connecting(self):
        for options in (dict(address=NAME), dict(address=""), dict(port=True), dict(port=0), dict(port=65536),
                        dict(server_name=""), dict(server_name="bad name"), dict(timeout=0),
                        dict(timeout=True), dict(timeout=float("nan")), dict(timeout=301)):
            with self.assertRaises(ValueError):
                self.configure(**options)
        with self.assertRaises(OSError):
            self.configure(ca_file=Path(self.files.dir, "missing.crt"))
        self.assertEqual(self.peer.connections, 0)

    def test_peer_without_a_listener_is_unavailable(self):
        with socket.socket() as unused:
            unused.bind((chat.route.LOOPBACK, 0))
            self.configure(port=unused.getsockname()[1])
            self.unavailable()

    def test_failed_ticket_cleanup_preserves_cancellation_or_deadline(self):
        from modules.gateway.admin import model_admission as admission

        client = admission.Admission(admission.AdmissionStore(**self.options), 1000)
        row = dict(company="acme", application="notes", environment="test",
                   provider="fixture", deployment="summary")
        for reason in (admission.Cancelled, admission.WaitExpired):
            self.peer.reply = b":0\r\n"
            self.peer.requests.clear()

            def interrupted():
                if not self.peer.requests:
                    return False
                self.peer.reply = b""
                if reason is admission.Cancelled:
                    return True
                time.sleep(1.05)
                return False

            with self.assertRaises(reason) as raised:
                client.acquire(row, interrupted)
            self.assertIn("cleanup was not confirmed", raised.exception.__notes__[0])
            self.assertEqual([request[4] for request in self.peer.requests], [b"join", b"leave"])

    def test_admission_lost_reply_is_not_replayed_or_sent_as_a_reservation(self):
        from modules.gateway.admin import model_admission as admission

        self.peer.reply = b""
        client = admission.Admission(admission.AdmissionStore(**self.options), 5000)
        row = dict(company="acme", application="notes", environment="test",
                   provider="fixture-provider", deployment="fixture-deployment")
        with self.assertRaises(admission.AdmissionError):
            client.acquire(row, lambda: False)
        initial, cleanup = self.peer.requests
        self.assertEqual(initial[:3], [b"EVAL", admission.ADMIT.encode(), b"1"])
        self.assertRegex(initial[3], rb"^model-admission:v1:[0-9a-f]{64}$")
        self.assertEqual((initial[4], cleanup[4]), (b"join", b"leave"))
        self.assertRegex(initial[5], rb"^[0-9a-f]{64}$")
        self.assertRegex(initial[6], rb"^[0-9a-f]{32}$")
        self.assertEqual(initial[5:], cleanup[5:])
        for value in row.values():
            self.assertNotIn(value.encode(), b"".join(initial[3:]))

    def test_only_the_fixed_reservation_is_accepted(self):
        store = self.configure()
        args = [quota.RESERVE, 1, "model-quota:v1:" + "a" * 64, 30, 12000, 20, 60]
        for index, value in enumerate(("other", True, "unknown", -1, 0, "20", 61)):
            with self.assertRaises(ValueError):
                store(*args[:index], value, *args[index + 1:])
        self.assertEqual(self.peer.connections, 0)


class StoreFixture(unittest.TestCase):
    @classmethod
    def start_store(cls):
        files = certificates(cls.enterClassContext(tempfile.TemporaryDirectory()))
        # Only the test server's own files are mounted. Run with their owner's UID.
        folder = Path(files.dir, "server")
        folder.mkdir()
        for name in ("ca.crt", "store.crt", "store.key"):
            shutil.copy(files.path(name), folder)
        manifest = model_quota_test.MANIFEST.read_text(encoding="utf-8")
        image, = re.findall(r"image: (docker.io/valkey/valkey:[^\s@]+@sha256:[0-9a-f]{64})", manifest)
        docker = model_quota_test.docker
        uid = str(os.getuid()) if hasattr(os, "getuid") else "10000"
        container = docker("run", "-d", "--rm", "--read-only", "--tmpfs", "/data", "--user", uid,
                           "--mount", f"type=bind,source={folder.resolve()},target=/tls,readonly",
                           "-p", "127.0.0.1::6379", image, "valkey-server", "--port", "0", "--tls-port", "6379",
                           "--tls-auth-clients", "yes", "--tls-ca-cert-file", "/tls/ca.crt",
                           "--tls-cert-file", "/tls/store.crt", "--tls-key-file", "/tls/store.key",
                           "--save", "", "--appendonly", "no", "--maxmemory-policy", "noeviction", timeout=120)
        cls.addClassCleanup(docker, "rm", "-f", container)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if "Ready to accept connections" in docker("logs", container):
                break
            time.sleep(0.5)
        else:
            raise AssertionError("TLS store did not start")
        address, port = docker("port", container, "6379/tcp").rsplit(":", 1)
        if address != chat.route.LOOPBACK:
            raise AssertionError("expected a loopback store")
        return dict(address=address, port=int(port), server_name=NAME, ca_file=files.path("ca.crt"),
                    cert_file=files.path("client.crt"), key_file=files.path("client.key"))


class SharedStoreTest(StoreFixture):
    local_provider = chat.ModelRouteTest.local_provider
    post = model_quota_test.SharedQuotaTest.post

    def test_two_gateways_share_one_mutually_authenticated_window(self):
        options = self.start_store()
        data = chat.load_toml(model_quota_test.REGISTRY)
        for row in data["application"]:
            row.update(requests_per_minute=3, tokens_per_minute=300)
        book = chat.Registry(data)
        provider = self.local_provider()
        gateways = []
        for _ in range(2):
            store = QuotaStore(**options)
            adapter = quota.ValkeyQuota(store, model_quota_test.synthetic_count, 7)
            server = chat.route.LocalRoute(book, chat.SCOPES.get, {"fixture": provider.server_port}, quota=adapter)
            gateways.append(self.enterContext(chat.serving(server)))

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(lambda i: self.post(gateways[i % 2]), range(6)))
        self.assertCountEqual(outcomes, [(200, None)] * 3 + [(429, "request_limit")] * 3)
        self.assertEqual(len(provider.calls), 3)
        self.assertEqual(self.post(gateways[1], caller="demo-live"), (200, None))
