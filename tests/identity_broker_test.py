"""The broker check's own logic, without a cluster: a correct hand-over passes; a company whose
discovery is wrong, a realm that does not send the sign-in to that company's broker, a broker that
sends it elsewhere, an authorization request with the wrong client, redirect, PKCE, state or scope,
and a company that refuses the request each make it fail. fetcher() runs against a real HTTPS
server on loopback, with throwaway certificates openssl makes for the test."""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "identity_broker", os.path.join(ROOT, "modules", "identity", "tests", "broker.py"))
broker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(broker)

DOMAIN = "example.invalid"
AUTH = f"https://auth.{DOMAIN}"
COMPANY = "acme"
ISSUER = "https://login.example.invalid/acme"
AUTHZ = "https://login.example.invalid/acme/authorize"
BROKER = f"{AUTH}/realms/mcp/broker/{COMPANY}"


class Site:
    """The platform and the company as fetch() sees them; each answer can be replaced."""

    def __init__(self, params=None, endpoint=AUTHZ, **answers):
        query = {"client_id": "platform", "redirect_uri": f"{BROKER}/endpoint", "response_type": "code",
                 "scope": "openid profile email", "code_challenge": "abc", "code_challenge_method": "S256",
                 "state": "xyz", "max_age": "0"}
        query.update(params or {})
        query = {k: v for k, v in query.items() if v is not None}
        self.answers = {
            ISSUER + "/.well-known/openid-configuration":
                (200, None, json.dumps({"issuer": ISSUER, "authorization_endpoint": endpoint})),
            # Relative, as Keycloak sends it.
            f"{AUTH}/realms/mcp/protocol/openid-connect/auth":
                (302, f"/realms/mcp/broker/{COMPANY}/login?client_id=mcp-clients&tab_id=t", ""),
            f"{BROKER}/login": (303, endpoint + ("&" if "?" in endpoint else "?")
                                + urllib.parse.urlencode(query, doseq=True), ""),
            AUTHZ: (200, None, "<html>sign in</html>"),
        }
        self.answers.update(answers)
        self.seen = []

    def fetch(self, url):
        self.seen.append(url)
        return self.answers[broker.base(url)]


def check(site, client_id="platform"):
    return broker.check(site.fetch, DOMAIN, COMPANY, ISSUER, client_id)


def failed(results):
    return [name for name, passed, _ in results if not passed]


class CheckTest(unittest.TestCase):
    def test_a_correct_hand_over_passes(self):
        site = Site()
        results = check(site)
        self.assertEqual(failed(results), [], results)
        self.assertEqual([n for n, _, _ in results], [
            "company discovery", "mcp sends acme to its broker", "broker sends to acme's authorization endpoint",
            "authorization request", "acme accepts the request"])
        start = urllib.parse.parse_qs(urllib.parse.urlsplit(site.seen[1]).query)
        self.assertEqual(start["max_age"], ["0"])
        self.assertEqual({k: v[0] for k, v in start.items() if k in (
            "client_id", "kc_idp_hint", "code_challenge_method", "response_type", "redirect_uri")},
            {"client_id": "mcp-clients", "kc_idp_hint": "acme", "code_challenge_method": "S256",
             "response_type": "code", "redirect_uri": broker.REDIRECT})

    def test_approval_requests_a_prompt_without_a_callback_deadline(self):
        for prompt, age, ok in (("login", None, True), (None, None, False), ("consent", None, False),
                                (["login", "login"], None, False), ("login", "0", False)):
            with self.subTest(prompt=prompt, age=age):
                site = Site(params={"prompt": prompt, "max_age": age})
                result = broker.check(site.fetch, DOMAIN, COMPANY, ISSUER, "platform", prompt_login=True)
                start = urllib.parse.parse_qs(urllib.parse.urlsplit(site.seen[1]).query, keep_blank_values=True)
                self.assertEqual(start["prompt"], ["login"])
                self.assertNotIn("max_age", start)
                self.assertEqual(failed(result), [] if ok else ["authorization request"])

    def test_a_wrong_discovery_document_stops_the_check(self):
        disc = ISSUER + "/.well-known/openid-configuration"
        for answer in ((404, None, ""), (200, None, "not json"), (200, None, "[]"),
                       (200, None, json.dumps({"issuer": "https://login.example.invalid/other",
                                               "authorization_endpoint": AUTHZ})),
                       (200, None, json.dumps({"issuer": ISSUER}))):
            results = check(Site(**{disc: answer}))
            self.assertEqual(failed(results), ["company discovery"], answer)
            self.assertEqual(len(results), 1)

    def test_a_realm_that_does_not_hand_over_fails(self):
        start = f"{AUTH}/realms/mcp/protocol/openid-connect/auth"
        for answer in ((200, None, "<html>platform sign-in</html>"),
                       (302, f"/realms/mcp/broker/other/login?x=1", ""),
                       (302, f"https://elsewhere.example.invalid/realms/mcp/broker/{COMPANY}/login", ""),
                       (302, None, "")):
            results = check(Site(**{start: answer}))
            self.assertEqual(failed(results), ["mcp sends acme to its broker"], answer)
            self.assertIn("is the link enabled", results[-1][2])

    def test_a_broker_that_sends_elsewhere_fails(self):
        for answer in ((200, None, "error page"), (303, "https://evil.example.invalid/authorize?x=1", ""),
                       (303, AUTHZ + "/more?x=1", ""), (303, None, "")):
            results = check(Site(**{f"{BROKER}/login": answer}))
            self.assertEqual(failed(results), ["broker sends to acme's authorization endpoint"], answer)

    def test_a_wrong_authorization_request_fails_and_says_why(self):
        cases = [
            ("client_id='other'", {"client_id": "other"}),
            ("redirect_uri=", {"redirect_uri": f"{AUTH}/realms/mcp/broker/other/endpoint"}),
            ("response_type='token'", {"response_type": "token"}),
            ("code_challenge_method='plain'", {"code_challenge_method": "plain"}),
            ("code_challenge_method=None", {"code_challenge_method": None}),
            ("max_age=None", {"max_age": None}),
            ("max_age='300'", {"max_age": "300"}),
            ("no code_challenge", {"code_challenge": None}),
            ("no state", {"state": None}),
            ("without openid", {"scope": "profile email"}),
            # A parameter given twice is not trusted, a blank second value included.
            ("client_id=None", {"client_id": ["platform", "other"]}),
            ("no state", {"state": ["xyz", ""]}),
        ]
        for words, params in cases:
            results = check(Site(params))
            self.assertEqual(failed(results), ["authorization request"], params)
            self.assertIn(words, results[3][2])

    def test_a_company_that_refuses_the_request_fails(self):
        for status, passes in ((400, False), (500, False), (200, True), (302, True)):
            results = check(Site(**{AUTHZ: (status, "/login" if status == 302 else None, "")}))
            self.assertEqual(failed(results), [] if passes else ["acme accepts the request"], status)

    def test_a_company_that_sends_the_browser_straight_back_fails(self):
        for location, words in ((f"{BROKER}/endpoint?error=unauthorized_client&state=xyz", "unauthorized_client"),
                                (f"{BROKER}/endpoint?state=xyz", "'none'"),
                                (None, "without a Location")):
            results = check(Site(**{AUTHZ: (302, location, "")}))
            self.assertEqual(failed(results), ["acme accepts the request"], location)
            self.assertIn(words, results[-1][2])

    def test_a_location_that_cannot_be_read_is_reported_not_raised(self):
        bad = "https://[auth.example.invalid/x"
        results = check(Site(**{AUTHZ: (400, bad, "")}))
        self.assertEqual(failed(results), ["acme accepts the request"])
        self.assertEqual(results[-1][2], "HTTP 400")
        results = check(Site(**{AUTHZ: (302, bad, "")}))
        self.assertEqual(failed(results), ["acme accepts the request"])
        self.assertIn("cannot be read", results[-1][2])
        # Earlier hops and a discovery endpoint that cannot be read fail their step, no traceback.
        self.assertEqual(failed(check(Site(**{f"{BROKER}/login": (303, bad, "")}))),
                         ["broker sends to acme's authorization endpoint"])
        self.assertEqual(failed(check(Site(endpoint=bad))), ["company discovery"])
        self.assertEqual(failed(check(Site(endpoint="/relative/auth"))), ["company discovery"])
        self.assertEqual(failed(check(Site(endpoint="http://auth.example.invalid/x"))), ["company discovery"])
        # The scheme's case does not matter.
        upper = "HTTPS" + AUTHZ[len("https"):]
        self.assertEqual(failed(check(Site(endpoint=upper, **{AUTHZ: (200, None, "")}))), [])

    def test_a_discovery_document_nested_too_deep_fails_its_step(self):
        site = Site()
        site.answers[ISSUER + "/.well-known/openid-configuration"] = (200, None, "[" * 100000)
        self.assertEqual(failed(check(site)), ["company discovery"])

    def test_an_endpoint_with_its_own_parameters(self):
        endpoint = AUTHZ + "?tenant=acme"
        self.assertEqual(failed(check(Site(endpoint=endpoint, **{AUTHZ: (200, None, "")}))), [])
        # The broker dropped or changed the endpoint's parameter.
        for site in (Site(endpoint=endpoint, **{f"{BROKER}/login": (303, AUTHZ + "?client_id=platform", ""),
                                                 AUTHZ: (200, None, "")}),
                     Site({"tenant": "other"}, endpoint=endpoint, **{AUTHZ: (200, None, "")})):
            results = check(site)
            self.assertEqual(failed(results), ["authorization request"])
            self.assertIn("tenant not kept from the endpoint", results[3][2])

    def test_main_reports_and_exits(self):
        args = ["--domain", DOMAIN, "--company", COMPANY, "--issuer", ISSUER, "--client-id", "platform"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            age = Site()
            login = Site(params={"prompt": "login", "max_age": None})

            def handover(url):
                return (age if len(age.seen) < 4 else login).fetch(url)

            self.assertEqual(broker.main(args, fetch=handover), 0)
            self.assertEqual(len(login.seen), 4)
        self.assertIn("ok   acme accepts the request: HTTP 200", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(broker.main(args, fetch=Site().fetch), 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(broker.main(args[:-1] + ["other"], fetch=Site().fetch), 1)
        self.assertIn("FAIL authorization request", out.getvalue())

        def down(url):
            raise broker.Failed(f"{url}: connection refused")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(broker.main(args, fetch=down), 1)
        self.assertIn("FAIL", out.getvalue())

    def test_main_needs_every_argument(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            broker.main(["--domain", DOMAIN, "--company", COMPANY, "--issuer", ISSUER])


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class FetcherTest(unittest.TestCase):
    """fetcher() against an HTTPS server on loopback whose certificate a throwaway CA signed."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()

        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=cls.dir, check=True, capture_output=True)
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-keyout", "ca.key", "-out", "ca.crt", "-days", "30", "-subj", "/CN=test CA",
                "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
        with open(os.path.join(cls.dir, "leaf.ext"), "w") as f:
            f.write("subjectAltName=DNS:auth.example.invalid,DNS:outside.invalid\n")
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=auth.example.invalid")
        openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial",
                "-out", "leaf.crt", "-days", "20", "-extfile", "leaf.ext")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    @contextlib.contextmanager
    def server(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/short":
                    # Says 100 bytes, sends 10 and closes.
                    self.send_response(400)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"0123456789")
                    return
                if self.path == "/start" or self.path.startswith("/mangled/"):
                    self.send_response(302 if self.path == "/start" else int(self.path.split("/")[2]))
                    self.send_header("Set-Cookie", "session=s1; Path=/")
                    self.send_header("Location", "/next" if self.path == "/start" else "https://[mangled/x")
                    body = b""
                else:
                    self.send_response(400 if self.path == "/bad" else 200)
                    body = (self.headers.get("Cookie") or "no cookie").encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(os.path.join(self.dir, "leaf.crt"), os.path.join(self.dir, "leaf.key"))
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield httpd.server_address[1]
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_a_redirect_that_cannot_be_read_is_returned_not_raised(self):
        with self.server() as port:
            fetch = broker.fetcher(os.path.join(self.dir, "ca.crt"), "127.0.0.1", DOMAIN)
            for code in broker.REDIRECTS:
                self.assertEqual(fetch(f"https://auth.{DOMAIN}:{port}/mangled/{code}")[:2],
                                 (code, "https://[mangled/x"), code)

    def test_a_cut_off_answer_is_a_failure(self):
        with self.server() as port:
            fetch = broker.fetcher(os.path.join(self.dir, "ca.crt"), "127.0.0.1", DOMAIN)
            with self.assertRaises(broker.Failed):
                fetch(f"https://auth.{DOMAIN}:{port}/short")

    def test_platform_hosts_go_to_the_address_and_cookies_are_kept(self):
        with self.server() as port:
            fetch = broker.fetcher(os.path.join(self.dir, "ca.crt"), "127.0.0.1", DOMAIN)
            status, location, _ = fetch(f"https://auth.{DOMAIN}:{port}/start")
            self.assertEqual((status, location), (302, "/next"))
            self.assertEqual(fetch(f"https://auth.{DOMAIN}:{port}/next"), (200, None, "session=s1"))
            # An error status is an answer, not an exception.
            self.assertEqual(fetch(f"https://auth.{DOMAIN}:{port}/bad")[0], 400)

    def test_a_platform_host_never_goes_through_a_proxy(self):
        # A proxy that is not listening: a platform host reached through it would fail.
        with self.server() as port, mock.patch.dict(os.environ, {"https_proxy": "http://127.0.0.1:9",
                                                                  "HTTPS_PROXY": "http://127.0.0.1:9",
                                                                  "no_proxy": "", "NO_PROXY": ""}):
            fetch = broker.fetcher(os.path.join(self.dir, "ca.crt"), "127.0.0.1", DOMAIN)
            self.assertEqual(fetch(f"https://auth.{DOMAIN}:{port}/next")[0], 200)
            # Other hosts still use it.
            with self.assertRaisesRegex(broker.Failed, "outside.invalid"):
                fetch(f"https://outside.invalid:{port}/next")
            with mock.patch.object(urllib.request.ProxyHandler, "proxy_open", return_value=None) as used:
                with self.assertRaises(broker.Failed):
                    broker.fetcher(None, "127.0.0.1", DOMAIN)(f"https://outside.invalid:{port}/next")
            self.assertTrue(used.called)

    def test_other_hosts_are_not_sent_to_the_address(self):
        with self.server() as port:
            fetch = broker.fetcher(os.path.join(self.dir, "ca.crt"), "127.0.0.1", DOMAIN)
            with self.assertRaises(broker.Failed):
                fetch(f"https://outside.invalid:{port}/next")

    def test_a_server_the_trusted_roots_do_not_cover_is_refused(self):
        with self.server() as port:
            fetch = broker.fetcher(None, "127.0.0.1", DOMAIN)
            with self.assertRaisesRegex(broker.Failed, "certificate verify failed"):
                fetch(f"https://auth.{DOMAIN}:{port}/next")

    def test_only_https_is_fetched(self):
        with self.assertRaisesRegex(broker.Failed, "not https"):
            broker.fetcher(None, None, DOMAIN)(f"http://auth.{DOMAIN}/x")

    def test_the_ca_file_is_added_to_the_default_roots(self):
        with mock.patch.object(ssl.SSLContext, "load_verify_locations") as load:
            broker.fetcher(os.path.join(self.dir, "ca.crt"), None, DOMAIN)
        # The default roots load first (on some systems through the same method, with cadata).
        self.assertEqual([c for c in load.call_args_list if "cafile" in c.kwargs],
                         [mock.call(cafile=os.path.join(self.dir, "ca.crt"))])


if __name__ == "__main__":
    unittest.main()
