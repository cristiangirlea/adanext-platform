"""Mutual TLS between the gateway and its backends (decision 0020): the internal CA and its issuer,
the gateway's client certificate, and the test server's TLS sidecar, its certificate and the
gateway's target for it, as rendered. MutualTlsTest makes certificates as those objects describe
them (openssl) and runs the handshakes between them on loopback; ScriptTest runs the sidecar's
start script with a stand-in nginx."""
import contextlib
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULES = os.path.join(ROOT, "modules")
CONF = os.path.join(MODULES, "mcp-test", "base", "tls.conf")
RUN = os.path.join(MODULES, "mcp-test", "base", "tls-run.sh")
INTERNAL = {"name": "platform-internal", "kind": "ClusterIssuer", "group": "cert-manager.io"}


def render(module):
    return rendered.render(os.path.join(MODULES, module, "profiles", "local"))


class Objects:
    @classmethod
    def load(cls):
        if not hasattr(cls, "certificates"):
            cls.certificates = render("certificates")
            cls.gateway = render("gateway")
            cls.mcp = render("mcp-test")
            cls.ca = rendered.find(cls.certificates, "Certificate", "platform-internal-ca", "cert-manager")
            cls.client = rendered.find(cls.gateway, "Certificate", "agentgateway-backend-client", "agentgateway-system")
            cls.server = rendered.find(cls.mcp, "Certificate", "mcp-everything-tls", "mcp-test")
            cls.backend = rendered.find(cls.mcp, "AgentgatewayBackend", "mcp-test", "agentgateway-system")
            cls.target = cls.backend["spec"]["mcp"]["targets"][0]["static"]
            deployment = rendered.find(cls.mcp, "Deployment", "mcp-everything", "mcp-test")
            cls.pod = deployment["spec"]["template"]["spec"]
            cls.containers = {c["name"]: c for c in cls.pod["containers"]}
            with open(CONF, encoding="utf-8") as f:
                cls.conf = f.read()
            cls.code = re.sub(r"#.*", "", cls.conf)
        return cls


class IssuerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.o = Objects.load()

    def test_the_internal_ca_signs_cluster_service_names_only(self):
        spec = self.o.ca["spec"]
        self.assertIs(spec["isCA"], True)
        self.assertEqual(spec["secretName"], "platform-internal-ca")
        self.assertEqual(spec["issuerRef"], {"name": "platform-root", "kind": "Issuer", "group": "cert-manager.io"})
        self.assertEqual(spec["nameConstraints"], {
            "critical": True, "permitted": {"dnsDomains": ["svc.cluster.local"]},
            "excluded": {"ipRanges": ["0.0.0.0/0", "::/0"]}})
        # Renewal keeps the key, and the Secret survives a prune.
        self.assertEqual(spec["privateKey"]["rotationPolicy"], "Never")
        self.assertEqual(self.o.ca["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/prune"], "disabled")
        issuer = rendered.find(self.o.certificates, "ClusterIssuer", "platform-internal")
        self.assertEqual(issuer["spec"], {"ca": {"secretName": "platform-internal-ca"}})

    def test_the_platform_ca_cannot_sign_a_cluster_service_name(self):
        platform = rendered.find(self.o.certificates, "Certificate", "platform-ca", "cert-manager")
        self.assertEqual(platform["spec"]["nameConstraints"]["permitted"]["dnsDomains"], ["${PLATFORM_DOMAIN}"])

    def test_the_gateway_s_certificate_is_for_client_use_and_names_it(self):
        spec = self.o.client["spec"]
        self.assertEqual(spec["issuerRef"], INTERNAL)
        self.assertEqual(spec["usages"], ["client auth", "digital signature"])
        self.assertEqual(spec["commonName"], "agentgateway-proxy.agentgateway-system.svc.cluster.local")
        self.assertEqual(spec["dnsNames"], [spec["commonName"]])
        self.assertEqual(spec["secretName"], "agentgateway-backend-client")
        self.assertEqual(spec["privateKey"]["rotationPolicy"], "Always")

    def test_the_server_s_certificate_is_for_server_use_and_the_name_the_gateway_calls(self):
        spec = self.o.server["spec"]
        self.assertEqual(spec["issuerRef"], INTERNAL)
        self.assertEqual(spec["usages"], ["server auth", "digital signature"])
        self.assertEqual(spec["dnsNames"], [self.o.target["host"]])
        self.assertNotIn("commonName", spec)

    def test_the_test_server_needs_the_certificates_module(self):
        with open(os.path.join(MODULES, "mcp-test", "module.toml"), "rb") as f:
            self.assertIn("certificates", tomllib.load(f)["needs"])


class TargetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.o = Objects.load()

    def test_the_gateway_calls_the_sidecar_with_its_client_certificate(self):
        t = self.o.target
        self.assertEqual((t["host"], t["port"], t["path"]), ("mcp-everything.mcp-test.svc.cluster.local", 3443, "/mcp"))
        # Its Secret's ca.crt is the internal CA: the server's certificate is checked against it, for the
        # host above. Nothing loosens that check.
        self.assertEqual(t["policies"], {"tls": {"mtlsCertificateRef": [{"name": self.o.client["spec"]["secretName"]}]}})
        self.assertEqual(self.o.backend["metadata"]["namespace"], self.o.client["metadata"]["namespace"])

    def test_the_service_and_the_ingress_policy_reach_the_sidecar_only(self):
        service = rendered.find(self.o.mcp, "Service", "mcp-everything", "mcp-test")
        self.assertEqual(service["spec"]["ports"], [{"name": "mcp", "port": 3443, "targetPort": "mcp"}])
        self.assertEqual(self.o.containers["tls"]["ports"], [{"name": "mcp", "containerPort": 3443}])
        self.assertNotIn("ports", self.o.containers["server"])
        policy = rendered.find(self.o.mcp, "NetworkPolicy", "from-gateway-only", "mcp-test")
        self.assertEqual([p for rule in policy["spec"]["ingress"] for p in rule["ports"]], [{"port": 3443}])


class SidecarTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.o = Objects.load()
        cls.tls = cls.o.containers["tls"]
        cls.env = {e["name"]: e["value"] for e in cls.o.containers["server"]["env"]}

    def directive(self, name):
        return re.findall(rf"^\s*{name}\s+([^;]+);", self.o.code, re.M)

    def test_the_server_listens_on_loopback_where_the_sidecar_passes_calls(self):
        self.assertEqual(self.env["HOST"], "127.0.0.1")
        self.assertEqual(self.directive("proxy_pass"), [f"http://127.0.0.1:{self.env['PORT']}"])
        probe = self.o.containers["server"]["readinessProbe"]
        self.assertIn(f"connect({self.env['PORT']}, '127.0.0.1')", " ".join(probe["exec"]["command"]))

    def test_it_requires_a_client_certificate_from_the_internal_ca_naming_the_gateway(self):
        self.assertEqual(self.directive("listen"), ["3443 ssl"])
        self.assertEqual(self.directive("ssl_protocols"), ["TLSv1.3"])
        self.assertEqual(self.directive("ssl_verify_client"), ["on"])
        # 0 allows no intermediate CA between the gateway's certificate and the internal CA.
        self.assertEqual(self.directive("ssl_verify_depth"), ["0"])
        # The server Secret's ca.crt, which is the internal CA (it signed that Secret's certificate).
        self.assertEqual(self.directive("ssl_client_certificate"), ["/etc/tls/ca.crt"])
        names = re.search(r"map \$ssl_client_s_dn \$gateway \{(.*?)\}", self.o.code, re.S).group(1)
        self.assertEqual(re.findall(r'"([^"]+)"\s+1;', names), ["CN=" + self.o.client["spec"]["commonName"]])
        self.assertRegex(names, r"default 0;")
        self.assertEqual(self.o.code.count("location"), 1)
        location = re.search(r"location / \{(.*)\n    \}", self.o.code, re.S).group(1)
        # The name is checked before anything is passed on.
        self.assertLess(location.index("if ($gateway = 0)"), location.index("proxy_pass"))
        self.assertRegex(location, r"if \(\$gateway = 0\) \{\s*return 403;\s*\}")

    def test_the_files_the_script_watches_are_the_ones_nginx_reads(self):
        self.assertEqual(self.directive("ssl_certificate"), ["/etc/tls/tls.crt"])
        self.assertEqual(self.directive("ssl_certificate_key"), ["/etc/tls/tls.key"])
        with open(RUN, encoding="utf-8") as f:
            script = f.read()
        self.assertIn("\ndir=/etc/tls\nconf=/etc/nginx/mtls/nginx.conf\nseconds=30\n", script)
        self.assertIn('set -- "$dir/tls.crt" "$dir/tls.key" "$dir/ca.crt"', script)
        # nginx takes the bucket size only before its first map.
        self.assertLess(self.o.code.index("map_hash_bucket_size 128;"), self.o.code.index("map "))
        mounts = {m["name"]: m for m in self.tls["volumeMounts"]}
        self.assertEqual(mounts["tls-certificate"], {"name": "tls-certificate", "mountPath": "/etc/tls", "readOnly": True})
        self.assertFalse([m for m in self.tls["volumeMounts"] if "subPath" in m])
        volumes = {v["name"]: v for v in self.o.pod["volumes"]}
        self.assertEqual(volumes["tls-certificate"]["secret"], {"secretName": self.o.server["spec"]["secretName"]})

    def test_streams_pass_unbuffered(self):
        self.assertEqual(self.directive("proxy_buffering"), ["off"])
        self.assertEqual(self.directive("proxy_request_buffering"), ["off"])
        self.assertEqual(self.directive("proxy_http_version"), ["1.1"])

    def test_it_runs_its_shipped_config_unprivileged(self):
        self.assertRegex(self.tls["image"], r"^nginxinc/nginx-unprivileged:[\w.-]+@sha256:[0-9a-f]{64}$")
        self.assertEqual(self.tls["command"], ["sh", "/etc/nginx/mtls/run.sh"])
        self.assertNotIn("env", self.tls)
        sc = self.tls["securityContext"]
        self.assertNotEqual(sc["runAsUser"], 0)
        self.assertIs(sc["readOnlyRootFilesystem"], True)
        self.assertIs(sc["allowPrivilegeEscalation"], False)
        self.assertEqual(sc["capabilities"]["drop"], ["ALL"])
        self.assertIn("memory", self.tls["resources"]["limits"])
        mounts = {m["name"]: m["mountPath"] for m in self.tls["volumeMounts"]}
        self.assertEqual(mounts, {"tls-config": "/etc/nginx/mtls", "tls-certificate": "/etc/tls", "tls-tmp": "/tmp"})
        volumes = {v["name"]: v for v in self.o.pod["volumes"]}
        cm = rendered.find(self.o.mcp, "ConfigMap", volumes["tls-config"]["configMap"]["name"], "mcp-test")
        with open(RUN, encoding="utf-8") as f:
            self.assertEqual(cm["data"], {"nginx.conf": self.o.conf, "run.sh": f.read()})
        self.assertIn("sizeLimit", volumes["tls-tmp"]["emptyDir"])


EKU = {"client auth": "clientAuth", "server auth": "serverAuth"}


class Certs:
    """Certificates made with openssl as the rendered objects describe them, in a folder of their own."""

    def __init__(self, folder):
        # A check that cannot run fails.
        if not shutil.which("openssl"):
            raise RuntimeError("the openssl command is needed to make the test certificates")
        self.dir = folder

    def openssl(self, *args):
        subprocess.run(["openssl", *args], cwd=self.dir, check=True, capture_output=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    def ca(self, name, ca_spec):
        """A CA with the rendered name constraints."""
        constraints = ca_spec["nameConstraints"]
        rules = [f"permitted;DNS:{d}" for d in constraints["permitted"]["dnsDomains"]]
        rules += ["excluded;IP:0.0.0.0/0.0.0.0" if r == "0.0.0.0/0" else "excluded;IP:::/::"
                  for r in constraints["excluded"]["ipRanges"]]
        self.openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                     "-keyout", f"{name}.key", "-out", f"{name}.crt", "-days", "30", "-subj", f"/CN={name}",
                     "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
                     "-addext", "nameConstraints=critical," + ",".join(rules))

    def leaf(self, name, spec, signer="ca", ca=False):
        """A certificate for a rendered Certificate's names and usages (or an intermediate CA)."""
        with open(self.path(f"{name}.ext"), "w") as f:
            if ca:
                f.write("basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n")
            else:
                usages = [EKU[u] for u in spec["usages"] if u in EKU]
                f.write("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                        f"extendedKeyUsage={','.join(usages)}\n"
                        f"subjectAltName={','.join('DNS:' + d for d in spec['dnsNames'])}\n")
        subject = f"/CN={spec['commonName']}" if "commonName" in spec else "/"
        self.openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                     "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", subject)
        self.openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{signer}.crt", "-CAkey", f"{signer}.key",
                     "-CAcreateserial", "-out", f"{name}.crt", "-days", "20", "-extfile", f"{name}.ext")


class MutualTlsTest(unittest.TestCase):
    """Handshakes between certificates made as the rendered objects describe them: the gateway's
    client certificate, the server's, and an internal CA with the rendered name constraints."""

    @classmethod
    def setUpClass(cls):
        o = Objects.load()
        cls.dir = tempfile.mkdtemp()
        # Class cleanups run even when setUpClass fails part way, unlike tearDownClass.
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)
        cls.host = o.target["host"]
        certs = Certs(cls.dir)
        certs.ca("ca", o.ca["spec"])
        certs.leaf("gateway", o.client["spec"])
        certs.leaf("server", o.server["spec"])
        certs.leaf("outside", {"usages": ["server auth"], "dnsNames": ["mcp.example.invalid"]})

    def path(self, name):
        return os.path.join(self.dir, name)

    @contextlib.contextmanager
    def server(self, leaf):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(self.path(f"{leaf}.crt"), self.path(f"{leaf}.key"))
        context.load_verify_locations(self.path("ca.crt"))
        context.verify_mode = ssl.CERT_REQUIRED
        listener = socket.create_server(("127.0.0.1", 0))
        listener.settimeout(10)
        seen = {}

        def serve():
            try:
                conn, _ = listener.accept()
                with context.wrap_socket(conn, server_side=True) as tls:
                    seen["peer"] = tls.getpeercert()
                    tls.sendall(b"x")
            except (OSError, ssl.SSLError) as e:
                seen["error"] = str(e)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1], seen
        finally:
            listener.close()
            thread.join(10)

    def call(self, server, client, host=None):
        with self.server(server) as (port, seen):
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(self.path("ca.crt"))
            context.load_cert_chain(self.path(f"{client}.crt"), self.path(f"{client}.key"))
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
                    with context.wrap_socket(sock, server_hostname=host or self.host) as tls:
                        tls.recv(1)
                error = None
            except (OSError, ssl.SSLError) as e:
                error = str(e)
        return error, seen

    def test_the_gateway_and_the_server_accept_each_other(self):
        error, seen = self.call("server", "gateway")
        self.assertIsNone(error)
        self.assertIn("peer", seen)

    def test_the_server_s_certificate_cannot_pass_as_the_gateway(self):
        error, seen = self.call("server", "server")
        self.assertIn("unsuitable certificate purpose", seen.get("error", ""))
        self.assertIsNotNone(error)

    def test_the_gateway_s_certificate_cannot_serve_a_backend(self):
        error, _ = self.call("gateway", "gateway", host=Objects.load().client["spec"]["dnsNames"][0])
        self.assertRegex(error or "", "unsuitable certificate purpose")

    def test_the_internal_ca_cannot_vouch_for_a_name_outside_the_cluster(self):
        error, _ = self.call("outside", "gateway", host="mcp.example.invalid")
        self.assertRegex(error or "", "permitted subtree violation")


class NginxTest(unittest.TestCase):
    """The shipped sidecar (tls.conf and tls-run.sh) in the pinned nginx image, with Docker: who it
    passes on, a whole new CA taken up without a restart, and a stop with the image's stop signal.
    Nothing listens upstream, so a call it passes on is answered 502."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("docker"):
            raise RuntimeError("Docker is needed to run the sidecar's image")
        o = Objects.load()
        cls.image = o.containers["tls"]["image"]
        cls.host = o.target["host"]
        cls.dir = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)
        os.chmod(cls.dir, 0o755)
        certs = Certs(os.path.join(cls.dir, "certs"))
        os.mkdir(certs.dir)
        cls.certs = certs
        for ca in ("ca", "ca2"):
            certs.ca(ca, o.ca["spec"])
            certs.leaf(f"{ca}-gateway", o.client["spec"], signer=ca)
            certs.leaf(f"{ca}-server", o.server["spec"], signer=ca)
        certs.leaf("other", {"usages": ["client auth"], "commonName": "other.mcp-test.svc.cluster.local",
                             "dnsNames": ["other.mcp-test.svc.cluster.local"]})
        certs.leaf("intermediate", {"commonName": "intermediate"}, ca=True)
        certs.leaf("chained", o.client["spec"], signer="intermediate")
        with open(certs.path("chained-full.crt"), "w") as f:
            for name in ("chained.crt", "intermediate.crt"):
                with open(certs.path(name)) as part:
                    f.write(part.read())
        made = time.time()
        cls.conf = os.path.join(cls.dir, "conf")
        cls.tls = os.path.join(cls.dir, "tls")
        for d in (cls.conf, cls.tls):
            os.mkdir(d)
            os.chmod(d, 0o755)
        shutil.copy(CONF, os.path.join(cls.conf, "nginx.conf"))
        shutil.copy(RUN, os.path.join(cls.conf, "run.sh"))
        cls.install("ca")
        name = f"backend-mtls-test-{os.getpid()}"
        cls.addClassCleanup(subprocess.run, ["docker", "rm", "-f", name], capture_output=True, timeout=60)
        r = subprocess.run(["docker", "run", "-d", "--name", name, "--user", "101", "--read-only", "--tmpfs", "/tmp",
                            "-v", f"{cls.conf}:/etc/nginx/mtls:ro", "-v", f"{cls.tls}:/etc/tls:ro",
                            "-p", "127.0.0.1::3443", "--entrypoint", "sh", cls.image,
                            "/etc/nginx/mtls/run.sh", "/etc/tls", "/etc/nginx/mtls/nginx.conf", "1"],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"docker run: {r.stderr.strip()}")
        cls.container = name
        port = subprocess.run(["docker", "port", name, "3443/tcp"], capture_output=True, text=True, timeout=60)
        cls.port = int(port.stdout.strip().splitlines()[0].rsplit(":", 1)[1])
        # The certificates start now by this computer's clock; a Docker VM's clock can lag behind it.
        end = time.time() + 120
        while True:
            now = subprocess.run(["docker", "exec", name, "date", "+%s"], capture_output=True, text=True, timeout=60)
            if now.returncode == 0 and int(now.stdout) > made + 1:
                break
            if time.time() > end:
                raise RuntimeError("the container's clock stays behind this computer's by over two minutes")
            time.sleep(1)

    @classmethod
    def install(cls, ca):
        """The Secret's three files: the server certificate, its key, the CA. Each is replaced whole, as
        the kubelet does, so the watcher never reads one half written."""
        for source, target in ((f"{ca}-server.crt", "tls.crt"), (f"{ca}-server.key", "tls.key"), (f"{ca}.crt", "ca.crt")):
            staged = os.path.join(cls.dir, target)
            shutil.copy(cls.certs.path(source), staged)
            os.chmod(staged, 0o644)
            os.replace(staged, os.path.join(cls.tls, target))

    def status(self, client=None, key=None, ca="ca"):
        """The answer to a call with this client certificate, or the handshake's error."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(self.certs.path(f"{ca}.crt"))
        if client:
            context.load_cert_chain(self.certs.path(client), self.certs.path(key or client.replace(".crt", ".key")))
        end = time.time() + 20
        while True:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
                    with context.wrap_socket(sock, server_hostname=self.host) as tls:
                        tls.sendall(b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        return int(tls.recv(64).split(b" ")[1])
            except (ConnectionError, ssl.SSLEOFError) as e:
                # The container is still starting.
                if time.time() > end:
                    return str(e)
                time.sleep(0.2)
            except (OSError, ssl.SSLError) as e:
                return str(e)

    def until(self, expected, *args, **kwargs):
        end = time.time() + 20
        while (got := self.status(*args, **kwargs)) != expected and time.time() < end:
            time.sleep(0.5)
        self.assertEqual(got, expected)

    def workers(self):
        ps = subprocess.run(["docker", "exec", self.container, "ps", "-o", "pid,args"],
                            capture_output=True, text=True, timeout=60, check=True).stdout
        found = sorted(line.split()[0] for line in ps.splitlines() if "worker process" in line)
        self.assertTrue(found, ps)
        return found

    def test_1_it_passes_on_only_the_gateway(self):
        self.assertEqual(self.status("ca-gateway.crt"), 502)
        # Without a certificate, with one through an intermediate CA, or the server's own: 400.
        self.assertEqual(self.status(), 400)
        self.assertEqual(self.status("chained-full.crt", "chained.key"), 400)
        self.assertEqual(self.status("ca-server.crt"), 400)
        self.assertEqual(self.status("ca2-gateway.crt"), 400)
        # Another name from the internal CA: 403.
        self.assertEqual(self.status("other.crt"), 403)

    def test_2_a_whole_new_ca_is_taken_up_without_a_restart(self):
        started = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", self.container],
                                 capture_output=True, text=True, timeout=60).stdout
        self.install("ca2")
        self.until(502, "ca2-gateway.crt", ca="ca2")
        self.assertEqual(self.status("ca-gateway.crt", ca="ca2"), 400)
        # The set is marked loaded once: the workers stay the same over the next few checks.
        workers = self.workers()
        time.sleep(3.5)
        self.assertEqual(self.workers(), workers)
        self.assertEqual(subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", self.container],
                                        capture_output=True, text=True, timeout=60).stdout, started)

    def test_3_a_stop_closes_an_open_stream_within_the_grace_period(self):
        # A server that never answers holds the call open, as an event stream does.
        subprocess.run(["docker", "exec", "-d", self.container, "sh", "-c",
                        "sleep 3600 | nc -l -s 127.0.0.1 -p 3001"],
                       capture_output=True, timeout=60, check=True)
        time.sleep(1)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(self.certs.path("ca2.crt"))
        context.load_cert_chain(self.certs.path("ca2-gateway.crt"), self.certs.path("ca2-gateway.key"))
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            with context.wrap_socket(sock, server_hostname=self.host) as tls:
                tls.sendall(b"GET /mcp HTTP/1.1\r\nHost: x\r\nAccept: text/event-stream\r\n\r\n")
                tls.settimeout(2)
                with self.assertRaises(TimeoutError):
                    tls.recv(1)
                begun = time.time()
                subprocess.run(["docker", "stop", "-t", "30", self.container], capture_output=True, timeout=90,
                               check=True)
                stopped = time.time() - begun
        # nginx waited for the open call, then closed it well before the runtime would kill it.
        self.assertGreater(stopped, 5)
        self.assertLess(stopped, 20)
        code = subprocess.run(["docker", "inspect", "-f", "{{.State.ExitCode}}", self.container],
                              capture_output=True, text=True, timeout=60).stdout.strip()
        self.assertEqual(code, "0")


FAKE_NGINX = """import os, signal, subprocess, sys, time
log = os.environ["FAKE_LOG"]
def note(line):
    with open(log, "a") as f:
        f.write(line + "\\n")
if "-s" in sys.argv:
    note("signal " + sys.argv[sys.argv.index("-s") + 1] + " " + sys.argv[sys.argv.index("-c") + 1])
    # The master takes a reload up unless it refuses the files when it reads them.
    if not os.path.exists(os.environ["FAKE_REJECT"]):
        with open(os.environ["FAKE_PID"]) as f:
            os.kill(int(f.read()), signal.SIGHUP)
    sys.exit(0)
if "-t" in sys.argv:
    refused = os.path.exists(os.environ["FAKE_REFUSE"])
    note("test refused" if refused else "test ok")
    sys.exit(1 if refused else 0)
slow = float(os.environ.get("FAKE_SLOW", "0"))
if slow:
    # Started in the background, nginx ignores QUIT until it sets its handler.
    note("starting")
    time.sleep(slow)
WORKER = "import os, time\\np = os.getppid()\\nwhile os.getppid() == p:\\n    time.sleep(0.05)\\n"
worker = subprocess.Popen([sys.executable, "-c", WORKER])
def quit(*_):
    worker.kill()
    note("quit")
    sys.exit(0)
def reload(*_):
    global worker
    old, worker = worker, subprocess.Popen([sys.executable, "-c", WORKER])
    old.kill()
    old.wait()
    note("reloaded")
signal.signal(signal.SIGQUIT, quit)
signal.signal(signal.SIGHUP, reload)
with open(os.environ["FAKE_PID"], "w") as f:
    f.write(str(os.getpid()))
note("start " + sys.argv[sys.argv.index("-c") + 1])
die = float(os.environ.get("FAKE_DIE", "0"))
start, parent = time.time(), os.getppid()
while not die or time.time() - start < die:
    # Left behind by a failed test: end with the script that started it.
    if os.getppid() != parent:
        break
    time.sleep(0.05)
worker.kill()
sys.exit(3 if die else 4)
"""

RELOAD = "signal reload /conf/nginx.conf"


@unittest.skipUnless(os.name == "posix", "signals between shell and nginx need a POSIX system; CI runs this on Linux")
class ScriptTest(unittest.TestCase):
    """tls-run.sh with a stand-in nginx that logs how it is started, tested and signalled."""

    def setUp(self):
        import support
        self.bash = support.find_bash()
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.tls = os.path.join(self.dir, "tls")
        os.mkdir(self.tls)
        for name in ("tls.crt", "tls.key", "ca.crt"):
            self.write(name, name)
        bin_dir = os.path.join(self.dir, "bin")
        os.mkdir(bin_dir)
        nginx = os.path.join(bin_dir, "nginx")
        with open(nginx, "w") as f:
            f.write(f"#!{sys.executable}\n" + FAKE_NGINX)
        os.chmod(nginx, 0o755)
        self.log = os.path.join(self.dir, "log")
        # While these exist, the stand-in refuses the files: in its test (nginx -t), or only when the
        # master reads them on reload, keeping its old workers.
        self.refuse = os.path.join(self.dir, "refuse")
        self.reject = os.path.join(self.dir, "reject")
        self.env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"], FAKE_LOG=self.log,
                        FAKE_REFUSE=self.refuse, FAKE_REJECT=self.reject, FAKE_PID=os.path.join(self.dir, "pid"))

    def write(self, name, text):
        with open(os.path.join(self.tls, name), "w") as f:
            f.write(text)

    def lines(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def start(self, seconds="30", wait=True, **env):
        proc = subprocess.Popen([self.bash, RUN, self.tls, "/conf/nginx.conf", seconds], env=dict(self.env, **env))
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        if wait:
            self.until(lambda: "start /conf/nginx.conf" in self.lines())
        return proc

    def until(self, condition, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            if condition():
                return
            time.sleep(0.05)
        self.fail(f"timed out; log: {self.lines()}")

    def test_a_changed_file_reloads_nginx_once(self):
        proc = self.start("1")
        time.sleep(2.5)
        self.assertNotIn(RELOAD, self.lines())
        self.write("ca.crt", "a renewed CA")
        self.until(lambda: "reloaded" in self.lines())
        # The new files are tested before the reload.
        self.assertEqual(self.lines()[-3:], ["test ok", RELOAD, "reloaded"])
        time.sleep(2.5)
        self.assertEqual(self.lines().count(RELOAD), 1)
        self.write("tls.key", "a renewed key")
        self.until(lambda: self.lines().count("reloaded") == 2)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(10), 0)

    def test_files_nginx_refuses_are_not_reloaded_and_are_tried_again(self):
        proc = self.start("1")
        open(self.refuse, "w").close()
        self.write("tls.crt", "a certificate that does not match its key")
        self.until(lambda: self.lines().count("test refused") >= 2)
        self.assertNotIn(RELOAD, self.lines())
        # Accepted later with no further change to the files: reloaded then, once.
        os.remove(self.refuse)
        self.until(lambda: RELOAD in self.lines())
        time.sleep(2.5)
        self.assertEqual(self.lines().count(RELOAD), 1)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(10), 0)

    def test_a_reload_the_master_refuses_is_tried_again(self):
        # nginx -s reload succeeds once the signal is sent; the master may still keep the old files.
        proc = self.start("1")
        open(self.reject, "w").close()
        self.write("tls.crt", "a renewed certificate")
        self.until(lambda: self.lines().count(RELOAD) >= 2)
        self.assertNotIn("reloaded", self.lines())
        os.remove(self.reject)
        self.until(lambda: "reloaded" in self.lines())
        time.sleep(2.5)
        self.assertEqual(self.lines().count("reloaded"), 1)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(10), 0)

    def test_a_stop_signal_stops_nginx_gracefully_at_once(self):
        # The image's stop signal (QUIT), TERM and INT, with the pod's 30-second watch interval.
        for sig in (signal.SIGQUIT, signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig):
                if os.path.exists(self.log):
                    os.remove(self.log)
                proc = self.start()
                begun = time.time()
                proc.send_signal(sig)
                self.assertEqual(proc.wait(10), 0)
                self.assertLess(time.time() - begun, 5)
                self.assertEqual(self.lines(), ["start /conf/nginx.conf", "quit"])

    def test_a_stop_before_nginx_sets_its_handler_is_not_lost(self):
        proc = self.start(wait=False, FAKE_SLOW="1.5")
        self.until(lambda: "starting" in self.lines())
        proc.send_signal(signal.SIGQUIT)
        self.assertEqual(proc.wait(10), 0)
        self.assertEqual(self.lines(), ["starting", "start /conf/nginx.conf", "quit"])

    def test_the_container_ends_when_nginx_ends(self):
        # Noticed at the next check, within one watch interval.
        proc = self.start("1", FAKE_DIE="0.5")
        self.assertEqual(proc.wait(10), 3)


if __name__ == "__main__":
    unittest.main()
