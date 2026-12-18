"""Local model process configuration, health and shutdown with synthetic dependencies."""
from contextlib import closing, nullcontext
from http.client import HTTPConnection
from pathlib import Path
import io
import json
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import model_route_test as chat
from model_store_test import certificates
from modules.gateway.admin import model_service as service
from modules.gateway.admin.model_keys import SigningKeys
from platformctl.common import Invalid
from support import ROOT


class ServiceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        certificates(cls.folder)

    def setUp(self):
        self.provider = self.enterContext(socket.socket())
        self.provider.bind((service.LOOPBACK, 0))
        self.provider.listen()
        self.port = self.provider.getsockname()[1]
        self.path = self.folder / "service.toml"
        self.registry = self.folder / "registry.toml"
        example = Path(ROOT, "config", "registry.example.toml").read_text(encoding="utf-8")
        self.registry.write_text(example, encoding="utf-8")
        self.config = f"""
registry = "registry.toml"
listen_port = 0
provider_port = {self.port}
timeout = 3
output_tokens = 32

[identity]
issuer = "https://issuer.example.invalid"
audience = "model"
snapshot = "keys.json"

[[binding]]
subject = "notes-service"
client = "notes-client"
company = "acme"
application = "notes"
environment = "live"

[store]
address = "192.0.2.1"
port = 6379
server_name = "store.example.invalid"
ca_file = "ca.crt"
cert_file = "client.crt"
key_file = "client.key"
"""
        self.keys = Mock()
        self.keys.refreshing.return_value = nullcontext()
        self.factory = Mock(return_value=self.keys)

    def build(self, text):
        self.path.write_text(text, encoding="utf-8")
        return service.configure(self.path, self.factory)

    def test_optional_shared_wait_uses_the_dedicated_store(self):
        with self.build(self.config) as service:
            self.assertIsNone(service.admission)
        with self.build("admission_wait_ms = 2500\n" + self.config) as service:
            self.assertEqual(service.admission.wait_ms, 2500)
            self.assertIs(service.admission.store, service.quota.evaluate)
        for setting in ("0", "10001", "true", "3.5"):
            with self.assertRaises(ValueError):
                self.build(f"admission_wait_ms = {setting}\n" + self.config).server_close()

    def test_one_bound_deployment_and_relative_files(self):
        with self.build(self.config) as server:
            self.factory.assert_called_once_with(self.folder / "keys.json",
                                                 issuer="https://issuer.example.invalid", audience="model")
            self.assertEqual(server.server_address[0], service.LOOPBACK)
            self.assertEqual(server.providers, {"fixture": self.port})
            self.assertEqual(server.quota.count_input.deployment, "summary-live")
            self.assertEqual(server.quota.output_tokens, 32)
            self.assertEqual(server.io_timeout, 3)
            self.keys.return_value = dict(iss="https://issuer.example.invalid", aud="model",
                                          sub="notes-service", azp="notes-client", company="acme")
            self.assertEqual(server.authenticate("fixture"), service.Scope("acme", "notes", "live"))

    def test_reject_invalid_settings_before_serving(self):
        for old, new in [
            ("registry.toml", "missing.toml"), ("listen_port", "other"), ("listen_port = 0", "listen_port = true"),
            ("listen_port = 0", "listen_port = 65536"), ("provider_port", "listen_port"),
            (f"provider_port = {self.port}", "provider_port = 0"), ("timeout = 3", "timeout = nan"),
            ("output_tokens = 32", "output_tokens = 0"), ("output_tokens = 32", "output_tokens = 24000"),
            ("[[binding]]", "[binding]"), ("notes-service", ""), ('"notes"', '"other"'),
            ('"live"', '"test"'), ("snapshot", "extra"), ("keys.json", " "), ("client.key", "missing.key"),
            ("192.0.2.1", "invalid"), ("server_name", "unknown"), ("client.key", "store.key"),
            ("timeout = 3", ""),
        ]:
            with self.subTest(old=old, new=new), self.assertRaises((Invalid, ValueError, OSError)):
                self.build(self.config.replace(old, new)).server_close()

    def test_invalid_cli_configuration_reports_no_file_or_input_data(self):
        with patch.object(service.sys, "argv", ["model_service"]), patch.object(service.sys, "stderr", io.StringIO()):
            self.assertEqual(service.main(), 2)
        self.path.write_text("invalid-setting", encoding="utf-8")
        with patch.object(service.sys, "argv", ["model_service", str(self.path)]), \
                patch.object(service.sys, "stderr", io.StringIO()) as errors, \
                patch.dict(service.sys.modules, {"modules.gateway.admin.model_verifier": Mock()}), \
                patch.object(service.signal, "signal"):
            self.assertEqual(service.main(), 1)
            self.assertNotIn(str(self.path), errors.getvalue())
            self.assertNotIn("invalid-setting", errors.getvalue())

    def test_listener_selection_and_separate_ports(self):
        with self.build(self.config) as first:
            port = first.server_port
        fixed = self.config.replace("listen_port = 0", f"listen_port = {port}")
        with self.build(fixed) as second:
            self.assertEqual(second.server_port, port)
            with self.assertRaises(OSError):
                self.build(fixed).server_close()
        with self.assertRaises(ValueError):
            self.build(fixed.replace(f"provider_port = {self.port}", f"provider_port = {port}")).server_close()
        with self.assertRaises(ValueError):
            self.build(fixed.replace("192.0.2.1", service.LOOPBACK).replace("6379", str(port))).server_close()

    def test_health_never_generates_or_reserves(self):
        with chat.serving(self.build(self.config)) as server:
            store = server.quota.evaluate
            store.ping = Mock()

            def get(path):
                with closing(HTTPConnection(*server.server_address, timeout=3)) as client:
                    client.request("GET", path)
                    with client.getresponse() as response:
                        self.assertEqual(response.read(), b"")
                        return response.status

            self.keys.ready.return_value = False
            self.assertEqual(get("/livez"), 200)
            self.assertEqual(get("/missing"), 404)
            self.assertEqual(get("/readyz"), 503)
            store.ping.assert_not_called()
            self.keys.ready.return_value = True
            self.assertEqual(get("/readyz"), 200)
            store.ping.assert_called_once_with()
            store.ping.side_effect = ValueError()
            self.assertEqual(get("/readyz"), 503)
            self.assertEqual(get("/livez"), 200)
            store.ping.side_effect = None
            self.keys.ready.side_effect = [True, False]
            self.assertEqual(get("/readyz"), 503)
            self.keys.ready.side_effect = None
            self.assertEqual(get("/readyz"), 200)
            self.provider.close()
            self.assertEqual(get("/readyz"), 503)
            self.assertEqual(store.ping.call_count, 4)
            self.keys.assert_not_called()

    def test_serialized_events_with_partial_writes(self):
        written = bytearray()

        def write(fd, line):
            written.extend(line[:5])
            return min(5, len(line))

        with patch.object(service.sys, "stdout", Mock()), patch.object(service.os, "write", write):
            with service.output() as send:
                workers = [threading.Thread(target=send, args=({"number": n},)) for n in range(25)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join()
        self.assertEqual(sorted(json.loads(line)["number"] for line in written.splitlines()), list(range(25)))

    def test_refresh_worker_inherits_daemon_status_except_in_background_mode(self):
        observed = []

        def observe(background):
            keys = SigningKeys(self.folder / "keys.json", "issuer", Mock())
            before = set(threading.enumerate())
            with keys.refreshing(background=background):
                observed.extend(t.daemon for t in threading.enumerate()
                                if t not in before and t.name == "workload-keys")

        for parent, background in [(True, False), (False, False), (False, True)]:
            caller = threading.Thread(target=observe, args=(background,), daemon=parent)
            caller.start()
            caller.join(3)
            self.assertFalse(caller.is_alive())
        self.assertEqual(observed, [True, False, True])

    def test_blocked_output_and_refresh_cannot_hold_shutdown(self):
        release = threading.Event()
        writing = threading.Event()
        refreshing = threading.Event()

        def write(fd, line):
            writing.set()
            release.wait(5)
            return 0

        def refresh():
            refreshing.set()
            release.wait(5)

        keys = SigningKeys(self.folder / "keys.json", "issuer", Mock())
        keys.refresh = refresh
        self.factory.return_value = keys
        with self.build(self.config) as server, patch.object(service.sys, "stdout", Mock()), \
                patch.object(service.os, "write", write):
            worker = threading.Thread(target=server.run, args=(lambda: True,))
            worker.start()
            try:
                self.assertTrue(refreshing.wait(2))
                self.assertTrue(writing.wait(2))
                worker.join(3.5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(server.fileno(), -1)
            finally:
                release.set()
                worker.join(3)

    def test_shutdown_waits_for_active_handler_and_releases_port(self):
        started = threading.Event()
        stopped = threading.Event()
        log = Mock(side_effect=lambda event: started.set())
        with self.build(self.config) as server, patch.object(service, "output", return_value=nullcontext(log)):
            worker = threading.Thread(target=server.run, args=(stopped.is_set,))
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                with socket.create_connection(server.server_address, timeout=3) as client:
                    client.sendall(b"GET /livez HTTP/1.0\r\n")
                    with server.condition:
                        self.assertTrue(server.condition.wait_for(lambda: server.pending, 2))
                    stopped.set()
                    worker.join(0.35)
                    self.assertTrue(worker.is_alive())
                    client.sendall(b"\r\n")
                    self.assertIn(b"200 OK", client.recv(256))
            finally:
                stopped.set()
                worker.join(4)
            self.assertFalse(worker.is_alive())
            self.assertFalse(server.pending)
            self.assertEqual(server.fileno(), -1)
            log.assert_called_once_with({"listening": server.server_port})

    def test_shutdown_has_a_deadline(self):
        started = threading.Event()
        stopped = threading.Event()
        log = Mock(side_effect=lambda event: started.set())
        with self.build(self.config) as server, patch.object(service, "output", return_value=nullcontext(log)):
            worker = threading.Thread(target=server.run, args=(stopped.is_set,), kwargs={"grace": 0.02})
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                with socket.create_connection(server.server_address, timeout=3) as client:
                    client.sendall(b"GET /livez HTTP/1.0\r\n")
                    with server.condition:
                        self.assertTrue(server.condition.wait_for(lambda: server.pending, 2))
                    stopped.set()
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                    log.assert_called_with({"outcome": "drain_timeout"})
                    self.assertEqual(server.fileno(), -1)
                with server.condition:
                    self.assertTrue(server.condition.wait_for(lambda: not server.pending, 3))
            finally:
                stopped.set()
                worker.join(4)
