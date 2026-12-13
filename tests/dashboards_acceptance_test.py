"""The dashboards module's acceptance check against a fake Grafana: it passes when every way in but
the identity module is closed and, with a session, each data source and dashboard answers; it names
each problem (anonymous access, a local password, the default administrator, a sign-in redirect
elsewhere or without PKCE, a failing data source, a dashboard saved from the browser, a stale
session); without a session it refuses to run unless told to check less, and never prints the
session."""
import base64
import contextlib
import http.server
import importlib.util
import io
import json
import os
import threading
import unittest
import unittest.mock
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location("dashboards_check", os.path.join(ROOT, "modules", "dashboards", "tests", "acceptance.py"))
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)

SESSION = "cookie-" + "d" * 32
ADMIN_PASSWORD = "admin-" + "e" * 32
AUTH = "https://auth.example.invalid"


class Grafana:
    """A fake Grafana that holds the module's settings unless told to break one."""

    def __init__(self, anonymous=False, password=False, admin=False, local_admin=False, login_status=400,
                 login_cookie=False, loki_open=False, proxy_refused=False,
                 auth_host=AUTH, pkce=True,
                 redirect=None, source_down=None, saveable=None, stale=False, health="ok", panel_source="metrics"):
        g = self

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 10

            def reply(self, code, body="", location=None):
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(code)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def signed_in(self):
                return f"grafana_session={SESSION}" in (self.headers.get("Cookie") or "") and not stale

            def do_GET(self):
                path = urllib.parse.urlsplit(self.path).path
                auth = self.headers.get("Authorization") or ""
                basic = auth.startswith("Basic ") and (
                    base64.b64decode(auth[6:]).decode().startswith("admin:") and admin
                    or base64.b64decode(auth[6:]).decode() == f"local-admin:{ADMIN_PASSWORD}" and local_admin)
                if path == "/api/health":
                    return self.reply(200, {"database": health})
                if path == "/login":
                    return self.reply(307, location="/login/generic_oauth?redirectTo=")
                if path == "/login/generic_oauth":
                    q = {"client_id": "grafana", "response_type": "code", "state": "st",
                         "redirect_uri": redirect or g.url + "/login/generic_oauth"}
                    if pkce:
                        q.update(code_challenge="ch", code_challenge_method="S256")
                    return self.reply(302, location=f"{auth_host}/realms/mcp/protocol/openid-connect/auth?"
                                                    + urllib.parse.urlencode(q))
                if not path.startswith("/api/"):
                    return self.reply(302, location="/login")
                if not (self.signed_in() or anonymous or basic):
                    return self.reply(401, {"message": "Unauthorized"})
                if path.startswith("/api/datasources/proxy/uid/logs/"):
                    if proxy_refused:
                        # Grafana itself refusing the data source: not the store's answer.
                        return self.reply(403, {"message": "access denied"})
                    if path.endswith("/loki/api/v1/status/buildinfo"):
                        return self.reply(200, {"version": "3"})
                    # The query port refuses Loki's own routes; Loki's own port serves them.
                    return self.reply(200 if loki_open else 403, "loki config" if loki_open else "")
                if path == "/api/user":
                    return self.reply(200, {"login": "operator"})
                if path.startswith("/api/datasources/uid/") and path.endswith("/health"):
                    uid = path.split("/")[4]
                    if uid == source_down:
                        return self.reply(400, {"status": "ERROR", "message": "connection refused"})
                    return self.reply(200, {"status": "OK", "message": "ok"})
                if path.startswith("/api/dashboards/uid/"):
                    uid = path.split("/")[4]
                    # A user who may edit sees canSave; only an editable provider clears provisioned.
                    return self.reply(200, {"meta": {"provisioned": uid != saveable, "canSave": True},
                                            "dashboard": {"uid": uid, "panels": [
                                                {"type": "row", "title": "r"},
                                                {"type": "timeseries", "title": "p",
                                                 "targets": [{"datasource": {"uid": panel_source}}]}]}})
                return self.reply(200, [])

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if urllib.parse.urlsplit(self.path).path == "/login":
                    if password:
                        self.send_response(200)
                        self.send_header("Set-Cookie", "other=1")
                        self.send_header("Set-Cookie", f"grafana_session={SESSION}; Path=/")
                        self.send_header("Content-Length", "0")
                        return self.end_headers()
                    if login_cookie:
                        # A refusal that still starts a session, after a cookie header of another case.
                        data = b"{}"
                        self.send_response(login_status)
                        self.send_header("Set-cookie", "other=1")
                        self.send_header("Set-Cookie", f"grafana_session={SESSION}; Path=/")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        return self.wfile.write(data)
                    return self.reply(login_status, {"messageId": "auth.client.notConfigured"})
                self.reply(404)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class CheckTest(unittest.TestCase):
    def run_against(self, *argv, session=SESSION, admin_password=ADMIN_PASSWORD, **kwargs):
        g = Grafana(**kwargs)
        self.addCleanup(g.close)
        env = {"GRAFANA_URL": g.url, "AUTH_URL": AUTH, "GRAFANA_SESSION": session,
               "GRAFANA_ADMIN_PASSWORD": admin_password}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.dict(os.environ, env):
            code = check.main(["--domain", "example.invalid", *argv])
        text = out.getvalue() + err.getvalue()
        self.assertNotIn(SESSION, text)
        self.assertNotIn(ADMIN_PASSWORD, text)
        return code, text

    def test_the_module_as_shipped_passes(self):
        code, text = self.run_against()
        self.assertEqual(code, 0, text)
        self.assertNotIn("FAIL", text)
        self.assertIn("PASS the local administrator, with its real password, at the login endpoint", text)
        self.assertIn("data source traces answers through Grafana", text)
        self.assertIn("dashboard platform-health loads", text)

    def test_each_way_in_besides_the_identity_module_fails(self):
        for kwargs, said in [
            (dict(anonymous=True), "FAIL anonymous /api/search -> 401"),
            (dict(password=True), "FAIL the image's default administrator, at the login endpoint"),
            (dict(login_status=500), "FAIL the image's default administrator, at the login endpoint"),
            (dict(login_cookie=True), "FAIL the image's default administrator, at the login endpoint"),
            (dict(admin=True), "FAIL the image's default administrator, over basic auth"),
            (dict(local_admin=True), "FAIL the local administrator, with its real password, over basic auth"),
        ]:
            with self.subTest(said=said):
                code, text = self.run_against(**kwargs)
                self.assertEqual(code, 1, text)
                self.assertIn(said, text)

    def test_a_log_store_reached_on_its_own_port_or_not_at_all_fails(self):
        for kwargs in (dict(loki_open=True), dict(proxy_refused=True)):
            with self.subTest(**kwargs):
                code, text = self.run_against(**kwargs)
                self.assertEqual(code, 1, text)
                self.assertIn("FAIL the log store's own routes are refused through Grafana", text)

    def test_a_sign_in_that_goes_elsewhere_or_without_pkce_fails(self):
        for kwargs, said in [
            (dict(auth_host="https://login.example.invalid"), "FAIL the sign-in page -> the identity module's mcp realm"),
            (dict(redirect="https://elsewhere.example.invalid/cb"), "FAIL as the client grafana"),
            (dict(pkce=False), "FAIL with PKCE (S256)"),
        ]:
            with self.subTest(said=said):
                code, text = self.run_against(**kwargs)
                self.assertEqual(code, 1, text)
                self.assertIn(said, text)

    def test_a_failing_data_source_or_a_saveable_dashboard_fails(self):
        for kwargs, said in [
            (dict(source_down="logs"), "FAIL data source logs answers"),
            (dict(saveable="platform-gateway"), "FAIL dashboard platform-gateway loads"),
            (dict(panel_source="elsewhere"), "FAIL dashboard platform-health: every panel"),
            (dict(health="locked"), "FAIL Grafana is up"),
        ]:
            with self.subTest(said=said):
                code, text = self.run_against(**kwargs)
                self.assertEqual(code, 1, text)
                self.assertIn(said, text)

    def test_a_stale_session_says_to_sign_in_again(self):
        code, text = self.run_against(stale=True)
        self.assertEqual(code, 1)
        self.assertIn("sign in again", text)

    def test_without_a_session_it_refuses_unless_told_to_check_less(self):
        code, text = self.run_against(session="")
        self.assertEqual(code, 2)
        self.assertIn("set GRAFANA_SESSION", text)
        code, text = self.run_against("--signed-out-only", session="")
        self.assertEqual(code, 0, text)
        self.assertIn("NOT RUN the data sources and dashboards", text)
        code, text = self.run_against("--signed-out-only", session="", anonymous=True)
        self.assertEqual(code, 1)

    def test_an_unreachable_grafana_fails(self):
        g = Grafana()
        url = g.url
        g.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                unittest.mock.patch.dict(os.environ, {"GRAFANA_URL": url, "AUTH_URL": AUTH, "GRAFANA_SESSION": SESSION}):
            self.assertEqual(check.main(["--domain", "example.invalid"]), 1)
        self.assertIn("FAIL Grafana is up, its database ok (not reachable:", out.getvalue())
        self.assertIn("NOT RUN the other checks", out.getvalue())


if __name__ == "__main__":
    unittest.main()
