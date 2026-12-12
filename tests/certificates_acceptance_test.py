"""The certificates acceptance check's own logic, without a cluster: a healthy setup passes; an issuer
that is not ready, a certificate not ready or about to expire, a platform host no Ingress serves
with TLS or serves from a Secret no platform Certificate writes, an expected host without a
Certificate, no host at all, or a host the CA does not verify each make it fail; Ingresses for other
hosts are left alone. served() runs against a real TLS server on loopback, with throwaway
certificates openssl makes for the test."""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "certificates_acceptance", os.path.join(ROOT, "modules", "certificates", "tests", "acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

# Dates follow the clock, so the checks main() makes with the real time keep passing.
NOW = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
LATER = (NOW + datetime.timedelta(days=60)).isoformat()
READY = {"conditions": [{"type": "Ready", "status": "True"}]}


def certificate(name, ns, hosts, ready=True, not_after=LATER, issuer="platform", kind="ClusterIssuer"):
    status = dict(READY) if ready else {"conditions": [{"type": "Ready", "status": "False"}]}
    if not_after:
        status["notAfter"] = not_after
    return {"metadata": {"name": name, "namespace": ns},
            "spec": {"secretName": name, "dnsNames": hosts,
                     "issuerRef": {"name": issuer, "kind": kind, "group": "cert-manager.io"}},
            "status": status}


def ingress(name, ns, hosts, secret):
    entry = {"hosts": hosts}
    if secret:
        entry["secretName"] = secret
    return {"metadata": {"name": name, "namespace": ns}, "spec": {"tls": [entry]}}


AUTH = certificate("auth-tls", "keycloak", ["auth.example.invalid"])
MCP = certificate("mcp-tls", "agentgateway-system", ["mcp.example.invalid"])
INGRESSES = [ingress("keycloak", "keycloak", ["auth.example.invalid"], "auth-tls"),
             ingress("mcp", "agentgateway-system", ["mcp.example.invalid"], "mcp-tls")]


class Cluster:
    def __init__(self, certs=(AUTH, MCP), ingresses=INGRESSES, issuer_ready=True, not_ready=()):
        self.certs, self.ingresses, self.issuer_ready = list(certs), list(ingresses), issuer_ready
        self.not_ready = set(not_ready)
        self.asked = []

    def run(self, args):
        self.asked.append(args)
        if args[:2] == ["get", "clusterissuers.cert-manager.io"]:
            ok = self.issuer_ready and args[2] not in self.not_ready
            return json.dumps({"status": READY if ok else {}})
        if args[:2] == ["get", "certificates.cert-manager.io"]:
            return json.dumps({"items": self.certs})
        if args[:2] == ["get", "ingresses.networking.k8s.io"]:
            return json.dumps({"items": self.ingresses})
        raise AssertionError(args)


def connect_ok(host):
    return NOW + datetime.timedelta(days=60)


def failed(results):
    return [name for name, passed, _ in results if not passed]


class CheckTest(unittest.TestCase):
    def test_a_healthy_setup_passes(self):
        results = acceptance.check(Cluster().run, connect_ok, NOW)
        self.assertEqual(failed(results), [])
        self.assertEqual([n for n, _, _ in results],
                         ["issuer platform ready", "issuer platform-internal ready", "keycloak/auth-tls ready",
                          "agentgateway-system/mcp-tls ready",
                          "auth.example.invalid ingress", "mcp.example.invalid ingress", "hosts to check",
                          "auth.example.invalid served", "mcp.example.invalid served"])

    def test_no_secret_is_read(self):
        cluster = Cluster()
        acceptance.check(cluster.run, connect_ok, NOW)
        self.assertFalse([a for a in cluster.asked if any("secret" in x for x in a)])

    def test_an_issuer_that_is_not_ready_fails(self):
        self.assertEqual(failed(acceptance.check(Cluster(issuer_ready=False).run, connect_ok, NOW)),
                         ["issuer platform ready", "issuer platform-internal ready"])
        self.assertEqual(failed(acceptance.check(Cluster(not_ready={"platform-internal"}).run, connect_ok, NOW)),
                         ["issuer platform-internal ready"])

    def test_internal_certificates_are_checked_for_readiness_and_never_served(self):
        client = certificate("agentgateway-backend-client", "agentgateway-system",
                             ["agentgateway-proxy.agentgateway-system.svc.cluster.local"], issuer="platform-internal")
        server = certificate("mcp-everything-tls", "mcp-test", ["mcp-everything.mcp-test.svc.cluster.local"],
                             issuer="platform-internal", not_after=(NOW + datetime.timedelta(days=3)).isoformat())
        asked = []
        results = acceptance.check(Cluster(certs=(AUTH, MCP, client, server)).run,
                                   lambda host: asked.append(host) or connect_ok(host), NOW)
        names = [n for n, _, _ in results]
        self.assertIn("agentgateway-system/agentgateway-backend-client ready", names)
        # Expiring within the week fails, as for the platform's own certificates.
        self.assertEqual(failed(results), ["mcp-test/mcp-everything-tls ready"])
        # Their names are cluster service names: no Ingress serves them, and none is connected to.
        self.assertEqual(sorted(asked), ["auth.example.invalid", "mcp.example.invalid"])
        self.assertFalse([n for n in names if "svc.cluster.local" in n])

    def test_a_host_whose_ingress_or_tls_block_is_missing_fails(self):
        no_tls = {"metadata": {"name": "mcp", "namespace": "agentgateway-system"}, "spec": {}}
        for ingresses in ([INGRESSES[0]], [INGRESSES[0], no_tls]):
            results = acceptance.check(Cluster(ingresses=ingresses).run, connect_ok, NOW)
            self.assertEqual(failed(results), ["mcp.example.invalid ingress"], ingresses)
        # And the other way round: the gateway's is served, identity's is not; a host that is not
        # served right is not contacted.
        seen = []
        results = acceptance.check(Cluster(ingresses=[INGRESSES[1]]).run,
                                   lambda host: seen.append(host) or connect_ok(host), NOW)
        self.assertEqual(failed(results), ["auth.example.invalid ingress"])
        self.assertEqual(seen, ["mcp.example.invalid"])

    def test_an_expected_host_without_a_platform_certificate_fails(self):
        for certs in ((AUTH,), (AUTH, certificate("mcp-tls", "agentgateway-system", ["mcp.example.invalid"],
                                                  issuer="elsewhere")),
                      (AUTH, certificate("mcp-tls", "agentgateway-system", ["mcp.example.invalid"], kind="Issuer")),
                      (AUTH, certificate("mcp-tls", "other-namespace", ["mcp.example.invalid"]))):
            results = acceptance.check(Cluster(certs=certs).run, connect_ok, NOW,
                                       expect=["auth.example.invalid", "mcp.example.invalid"])
            self.assertEqual(failed(results), ["mcp.example.invalid ingress"], certs)

    def test_a_platform_host_served_from_another_secret_or_none_fails(self):
        for ing in (ingress("mcp", "agentgateway-system", ["mcp.example.invalid"], None),
                    ingress("mcp", "agentgateway-system", ["mcp.example.invalid"], "hand-made"),
                    ingress("mcp", "agentgateway-system", ["mcp.example.invalid"], "auth-tls")):
            results = acceptance.check(Cluster(ingresses=[INGRESSES[0], ing]).run, connect_ok, NOW)
            self.assertEqual(failed(results), ["mcp.example.invalid ingress"], ing)
        # A second Ingress for the same host from another Secret fails too.
        extra = ingress("mcp-other", "agentgateway-system", ["mcp.example.invalid"], "hand-made")
        results = acceptance.check(Cluster(ingresses=INGRESSES + [extra]).run, connect_ok, NOW)
        self.assertEqual(failed(results), ["mcp.example.invalid ingress"])

    def test_a_certificate_that_does_not_cover_the_host_fails(self):
        wrong = certificate("mcp-tls", "agentgateway-system", ["other.example.invalid"])
        results = acceptance.check(Cluster(certs=(AUTH, wrong)).run, connect_ok, NOW, expect=["mcp.example.invalid"])
        self.assertIn("mcp.example.invalid ingress", failed(results))

    def test_ingresses_for_other_hosts_are_left_alone(self):
        unrelated = ingress("shop", "shop", ["shop.example.invalid"], "issued-elsewhere")
        no_secret = ingress("blog", "blog", ["blog.example.invalid"], None)
        seen = []
        results = acceptance.check(Cluster(ingresses=INGRESSES + [unrelated, no_secret]).run,
                                   lambda host: seen.append(host) or connect_ok(host), NOW)
        self.assertEqual(failed(results), [])
        self.assertEqual(sorted(seen), ["auth.example.invalid", "mcp.example.invalid"])

    def test_no_host_at_all_fails(self):
        results = acceptance.check(Cluster(certs=(), ingresses=[]).run, connect_ok, NOW)
        self.assertEqual(failed(results), ["hosts to check"])

    def test_a_certificate_not_ready_expiring_or_without_expiry_fails(self):
        soon = (NOW + datetime.timedelta(days=3)).isoformat()
        for cert in (certificate("auth-tls", "keycloak", ["auth.example.invalid"], ready=False),
                     certificate("auth-tls", "keycloak", ["auth.example.invalid"], not_after=soon),
                     certificate("auth-tls", "keycloak", ["auth.example.invalid"], not_after=None),
                     certificate("auth-tls", "keycloak", ["auth.example.invalid"], not_after="soon")):
            results = acceptance.check(Cluster(certs=(cert, MCP)).run, connect_ok, NOW)
            self.assertEqual(failed(results), ["keycloak/auth-tls ready"], cert["status"])

    def test_a_host_the_ca_does_not_verify_or_soon_expiring_fails(self):
        def refuses(host):
            if host == "mcp.example.invalid":
                raise acceptance.Failed("certificate verify failed")
            return connect_ok(host)

        def expiring(host):
            return NOW + datetime.timedelta(days=2 if host == "mcp.example.invalid" else 60)
        for connect in (refuses, expiring):
            self.assertEqual(failed(acceptance.check(Cluster().run, connect, NOW)), ["mcp.example.invalid served"])

    def test_main_needs_a_ca_file_holding_a_certificate(self):
        with tempfile.TemporaryDirectory() as d:
            bad = os.path.join(d, "bad.crt")
            with open(bad, "w") as f:
                f.write("not a certificate")
            for path, why in ((bad, "not a PEM certificate"), (os.path.join(d, "missing.crt"), "missing.crt")):
                out = io.StringIO()
                with mock.patch.object(acceptance, "kubectl", lambda context: Cluster().run), \
                        mock.patch.object(acceptance, "served", lambda host, cadata, address: connect_ok(host)), \
                        contextlib.redirect_stdout(out):
                    self.assertEqual(acceptance.main(["--ca-file", path]), 1)
                self.assertRegex(out.getvalue(), f"^FAIL .*{why}")

    def run_main(self, cluster, *extra):
        with tempfile.TemporaryDirectory() as d:
            ca = os.path.join(d, "platform-ca.crt")
            with open(ca, "w") as f:
                f.write("-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----\n")
            seen = []
            out = io.StringIO()
            with mock.patch.object(acceptance, "kubectl", lambda context: cluster), \
                    mock.patch.object(acceptance, "served",
                                      lambda host, cadata, address: seen.append((cadata, address)) or connect_ok(host)), \
                    contextlib.redirect_stdout(out):
                code = acceptance.main(["--ca-file", ca, *extra])
            return code, out.getvalue(), seen

    def test_main_passes_the_ca_and_address_and_reports(self):
        code, out, seen = self.run_main(Cluster().run, "--address", "192.0.2.10")
        self.assertEqual(code, 0, out)
        code, out, _ = self.run_main(Cluster(certs=(AUTH,)).run, "--expect", "mcp.example.invalid")
        self.assertEqual(code, 1)
        self.assertIn("FAIL mcp.example.invalid ingress", out)
        self.assertEqual({a for _, a in seen}, {"192.0.2.10"})
        self.assertTrue(all("BEGIN CERTIFICATE" in c for c, _ in seen))
        code, out, _ = self.run_main(Cluster(issuer_ready=False).run)
        self.assertEqual(code, 1)
        self.assertIn("FAIL issuer platform ready", out)

    def test_main_exits_one_when_kubectl_fails(self):
        def broken(args):
            raise acceptance.Failed("kubectl get: no context")
        code, out, _ = self.run_main(broken)
        self.assertEqual(code, 1)
        self.assertIn("FAIL kubectl get: no context", out)


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command to make test certificates")
class ServedTest(unittest.TestCase):
    """served() against a TLS server on loopback, with a CA limited to example.invalid."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()

        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=cls.dir, check=True, capture_output=True)

        def ca(name, constraint=None):
            ext = ["-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign"]
            if constraint:
                # As the local CA: the platform's domain, and no IP address.
                ext += ["-addext", f"nameConstraints=critical,permitted;DNS:{constraint},"
                                   "excluded;IP:0.0.0.0/0.0.0.0,excluded;IP:::/::"]
            openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", f"{name}.key", "-out", f"{name}.crt", "-days", "30", "-subj", f"/CN={name}", *ext)

        def leaf(name, host, signer, san=None):
            with open(os.path.join(cls.dir, f"{name}.ext"), "w") as f:
                f.write(f"subjectAltName={san or 'DNS:' + host}\n")
            openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={host}")
            openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{signer}.crt", "-CAkey", f"{signer}.key",
                    "-CAcreateserial", "-out", f"{name}.crt", "-days", "20", "-extfile", f"{name}.ext")

        ca("platform", constraint="example.invalid")
        ca("other")
        leaf("auth", "auth.example.invalid", "platform")
        leaf("outside", "outside.test", "platform")
        leaf("address", "127.0.0.1", "platform", san="IP:127.0.0.1")
        leaf("foreign", "auth.example.invalid", "other")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def read(self, name):
        with open(os.path.join(self.dir, name)) as f:
            return f.read()

    @contextlib.contextmanager
    def server(self, leaf):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(os.path.join(self.dir, f"{leaf}.crt"), os.path.join(self.dir, f"{leaf}.key"))
        listener = socket.create_server(("127.0.0.1", 0))
        listener.settimeout(10)

        def serve():
            try:
                conn, _ = listener.accept()
                with context.wrap_socket(conn, server_side=True) as tls:
                    tls.recv(1)
            except (OSError, ssl.SSLError):
                pass
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1]
        finally:
            listener.close()
            thread.join(10)

    def served(self, leaf, host, ca="platform"):
        with self.server(leaf) as port:
            return acceptance.served(host, self.read(f"{ca}.crt"), address="127.0.0.1", port=port, timeout=10)

    def test_a_certificate_from_the_ca_for_the_host_is_verified(self):
        # Only the given CA: the system's trusted CAs are never loaded.
        with mock.patch.object(ssl.SSLContext, "load_default_certs", side_effect=AssertionError("system CAs")), \
                mock.patch.object(ssl.SSLContext, "set_default_verify_paths", side_effect=AssertionError("system CAs")):
            expiry = self.served("auth", "auth.example.invalid")
        self.assertGreater(expiry, datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=15))

    def test_another_cas_certificate_is_refused(self):
        with self.assertRaisesRegex(acceptance.Failed, "certificate verify failed"):
            self.served("foreign", "auth.example.invalid")

    def test_a_certificate_for_another_host_is_refused(self):
        with self.assertRaisesRegex(acceptance.Failed, "certificate verify failed|match"):
            self.served("auth", "mcp.example.invalid")

    def test_the_cas_name_constraints_are_enforced(self):
        # A name outside the platform's domain fails even though the CA signed it.
        with self.assertRaisesRegex(acceptance.Failed, "permitted subtree violation"):
            self.served("outside", "outside.test")

    def test_the_ca_signs_no_ip_address(self):
        with self.assertRaisesRegex(acceptance.Failed, "excluded subtree violation"):
            self.served("address", "127.0.0.1")

    def test_a_ca_that_is_not_pem_fails(self):
        with self.assertRaisesRegex(acceptance.Failed, "does not load"):
            acceptance.served("auth.example.invalid", "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n",
                              address="127.0.0.1", port=1)


if __name__ == "__main__":
    unittest.main()
