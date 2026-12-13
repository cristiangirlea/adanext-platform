"""The gateway acceptance check's own logic, without a cluster: where it reads the domain, and that
an unreachable, open, closed or half-broken gateway fails its checks instead of passing them."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "acceptance", os.path.join(ROOT, "modules", "gateway", "tests", "acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

DOMAIN = "lab.example.invalid"
SIG = "c2lnbmF0dXJl"
SERVED = '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18"}}'


class Fake(acceptance.Gateway):
    """A platform whose HTTP answers come from `answer(gateway, url, headers)`. Tokens are minted
    locally with a fake clock (10 s lifetime, like mcp-smoke's) unless `mint` is off."""

    def __init__(self, answer, mint=True, noaud_has_audience=False):
        with mock.patch.dict(os.environ, {}, clear=True):
            super().__init__(DOMAIN, "not-a-secret", None)
        self.answer = answer
        self.mint = mint
        self.noaud_has_audience = noaud_has_audience
        self.now = 1_000_000.0
        self.clock = lambda: self.now
        self.sleep = self.wait
        self.slept = []
        self.minted = 0

    def wait(self, seconds):
        self.slept.append(seconds)
        self.advance(seconds)

    def advance(self, seconds):
        self.now += seconds

    def http(self, url, data=None, headers=None, method=None):
        self.data = data
        return self.answer(self, url, headers or {})

    def token(self, client_id):
        if not self.mint:
            return super().token(client_id)
        self.minted += 1
        aud = self.mcp if client_id == "mcp-smoke" or self.noaud_has_audience else "account"
        body = {"sub": "s", "aud": aud, "azp": client_id, "exp": self.now + 10, "n": self.minted}
        return f"{acceptance.b64({'alg': 'RS256', 'kid': 'k1'})}.{acceptance.b64(body)}.{SIG}"


def honest(g, url, headers):
    """Serves a token only if it is signed, has the gateway audience and has not expired."""
    tok = headers.get("authorization", "").removeprefix("Bearer ")
    try:
        ok = (acceptance.header(tok).get("alg") == "RS256" and tok.endswith("." + SIG)
              and g.mcp in acceptance.audiences(tok) and acceptance.claims(tok)["exp"] > g.clock())
    except (ValueError, IndexError, KeyError):
        ok = False
    return (200, {}, SERVED) if ok else (401, {}, "")


def refusals(g, wait=75):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        acceptance.refuse(g, wait)
    return g.results, out.getvalue()


class SettingsFile(unittest.TestCase):
    """A scratch checkout whose config/platform.local.toml each test writes."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        os.makedirs(os.path.join(self.root, "config"))
        patch = mock.patch.object(acceptance, "ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)

    def settings(self, text):
        with open(os.path.join(self.root, "config", "platform.local.toml"), "w") as f:
            f.write(text)


class DomainTest(SettingsFile):
    def domain(self, flag, env):
        with mock.patch.dict(os.environ, env, clear=True):
            return acceptance.domain_from(mock.Mock(domain=flag))

    def test_flag_then_environment_then_settings(self):
        self.settings('[cluster]\ndomain = "from-settings.example.invalid"\n')
        self.assertEqual(self.domain("flag.example.invalid", {"PLATFORM_DOMAIN": "env.example.invalid"}),
                         "flag.example.invalid")
        self.assertEqual(self.domain(None, {"PLATFORM_DOMAIN": "env.example.invalid"}), "env.example.invalid")
        self.assertEqual(self.domain(None, {}), "from-settings.example.invalid")

    def test_no_domain_anywhere_stops(self):
        with self.assertRaises(SystemExit) as stop:
            self.domain(None, {})
        self.assertIn("no domain", str(stop.exception))

    def test_a_secret_is_required(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as stop:
            acceptance.main(["--domain", DOMAIN])
        self.assertEqual(str(stop.exception), "set MCP_SMOKE_SECRET")


class VerdictTest(unittest.TestCase):
    def test_an_honest_gateway_passes_every_refusal(self):
        results, out = refusals(Fake(honest))
        self.assertEqual(results, [True] * 4, out)

    def test_an_unreachable_platform_passes_nothing(self):
        g = Fake(lambda g, url, headers: (503, {}, "upstream unavailable"), mint=False)
        with contextlib.redirect_stdout(io.StringIO()):
            acceptance.discovery(g)
            acceptance.sign_in(g)
            # With no identity provider there is no token: the run stops instead of passing.
            with self.assertRaises(SystemExit) as stop:
                acceptance.let_through(g)
        self.assertIn("no token for mcp-smoke: HTTP 503", str(stop.exception))
        self.assertTrue(g.results)
        self.assertFalse(any(g.results), "a check passed against a platform that answers nothing")

    def test_a_gateway_that_lets_everything_through_fails_every_refusal(self):
        results, _ = refusals(Fake(lambda g, url, headers: (200, {}, SERVED)))
        self.assertEqual(results, [False] * 4)

    def test_a_gateway_that_refuses_everything_fails_every_refusal(self):
        results, _ = refusals(Fake(lambda g, url, headers: (401, {}, "")))
        self.assertEqual(results, [False] * 4)

    def test_a_null_result_fails_instead_of_stopping_the_run(self):
        g = Fake(lambda g, url, headers: (200, {}, '{"jsonrpc":"2.0","id":1,"result":null}'))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            acceptance.let_through(g)
        self.assertIn("FAIL  valid token -> initialize", out.getvalue())
        self.assertIn("FAIL  valid token -> tools/list", out.getvalue())

    def test_a_json_rpc_error_is_not_a_served_control(self):
        def answer(g, url, headers):
            status, hdrs, body = honest(g, url, headers)
            if status == 200:
                return 200, hdrs, '{"jsonrpc":"2.0","id":1,"error":{"code":-32603}}'
            return status, hdrs, body
        results, _ = refusals(Fake(answer))
        self.assertEqual(results, [False] * 4)

    def test_the_audience_refusal_needs_a_token_without_the_audience(self):
        results, out = refusals(Fake(honest, noaud_has_audience=True))
        self.assertFalse(results[0])
        self.assertIn("but the token has the gateway audience", out)

    def test_the_expiry_refusal_needs_an_expired_token(self):
        results, out = refusals(Fake(honest), wait=0)
        self.assertFalse(results[3])
        self.assertIn("not expired yet", out)

    def test_the_expiry_refusal_needs_the_token_served_before_the_wait(self):
        g = Fake(honest)
        with contextlib.redirect_stdout(io.StringIO()):
            acceptance.refuse(g, 75)
        old = g.minted

        def answer(g, url, headers):
            # A gateway that refuses one particular good token from the start.
            tok = headers["authorization"].removeprefix("Bearer ")
            if acceptance.claims(tok).get("n") == old_n:
                return 401, {}, ""
            return honest(g, url, headers)
        # The token used for the expiry check is the one minted just before the last control.
        old_n = old - 1
        results, out = refusals(Fake(answer))
        self.assertFalse(results[3], out)
        self.assertIn("not served before the wait", out)

    def test_unsigned_keeps_every_header_field_but_the_algorithm(self):
        tok = Fake(honest).token("mcp-smoke")
        bare = acceptance.unsigned(tok)
        self.assertEqual(acceptance.header(bare), {"alg": "none", "kid": "k1"})
        self.assertEqual(bare.split(".")[1], tok.split(".")[1])
        self.assertEqual(bare.split(".")[2], "")

    def test_a_tool_error_that_quotes_the_input_is_not_a_result(self):
        error = {"result": {"isError": True, "content": [{"type": "text", "text": "acceptance failed"}]}}
        self.assertIsNone(acceptance.tool_text(error))
        self.assertEqual(acceptance.tool_text({"result": {"content": [{"type": "text", "text": "Echo: acceptance"}]}}),
                         "Echo: acceptance")

    def test_metadata_with_an_error_status_is_not_read(self):
        def answer(g, url, headers):
            if "authorization" not in headers and url == g.mcp:
                return 401, {"www-authenticate": f'Bearer resource_metadata="{g.mcp}/meta"'}, ""
            doc = {"resource": g.mcp, "authorization_servers": [g.realm]}
            return 500, {}, json.dumps(doc)
        g = Fake(answer)
        with contextlib.redirect_stdout(io.StringIO()):
            acceptance.discovery(g)
        # The 401 passes; the metadata checks fail though the bodies hold the right fields.
        self.assertEqual(g.results[:4], [True, False, False, False])

    def test_the_echo_check_needs_a_successful_tool_result(self):
        def answer(g, url, headers):
            return 200, {}, json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                "protocolVersion": "2025-06-18", "tools": [{"name": "echo"}],
                "isError": True, "content": [{"type": "text", "text": "acceptance"}]}})
        g = Fake(answer)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            acceptance.let_through(g)
        self.assertIn("FAIL  valid token -> tools/call echo", out.getvalue())


TOOL_REFUSAL = {"isError": True, "content": [{"type": "text", "text": (
    "This tool needs a fresh sign-in: sign in again (OpenID Connect prompt=login) and call it within 300 seconds.")}]}


def marked(list_get_env=True, refusal=TOOL_REFUSAL, echo=True):
    """The test server behind a gateway that marks get-env for approval: a token without auth_time
    gets `refusal` for it; echo answers when `echo` is on."""
    def answer(g, url, headers):
        msg = json.loads(g.data) if g.data else {}
        params = msg.get("params") or {}
        if msg.get("method") == "tools/list":
            tools = [{"name": "echo"}] + ([{"name": "get-env"}] if list_get_env else [])
            result = {"tools": tools}
        elif msg.get("method") == "tools/call" and params.get("name") == "get-env":
            tok = headers.get("authorization", "").removeprefix("Bearer ")
            fresh = "auth_time" in acceptance.claims(tok)
            result = {"content": [{"type": "text", "text": "{}"}]} if fresh or refusal is None else refusal
            if isinstance(result, dict) and "error" in result:
                return 200, {}, json.dumps({"jsonrpc": "2.0", "id": msg["id"], **result})
        elif msg.get("method") == "tools/call":
            text = params["arguments"]["message"] if echo else "unavailable"
            result = {"content": [{"type": "text", "text": f"Echo: {text}"}], "isError": not echo}
        else:
            result = {"protocolVersion": "2025-06-18"}
        return 200, {"mcp-session-id": "s1"}, json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": result})
    return answer


def run_approval(answer, auth_time=False):
    g = Fake(answer)
    if auth_time:
        minted = g.token
        g.token = lambda client_id: _with_auth_time(minted(client_id))
    with contextlib.redirect_stdout(io.StringIO()) as out:
        acceptance.approval(g)
    return g.results, out.getvalue()


def _with_auth_time(tok):
    head, body, sig = tok.split(".")
    return f"{head}.{acceptance.b64({**acceptance.claims(tok), 'auth_time': 1})}.{sig}"


class ApprovalTest(unittest.TestCase):
    def test_a_marked_tool_refused_with_its_words_passes(self):
        results, out = run_approval(marked())
        self.assertEqual(results, [True, True], out)

    def test_a_json_rpc_error_with_its_words_is_a_refusal_too(self):
        refusal = {"error": {"code": -32001, "message": (
            "This tool needs a fresh sign-in: sign in again (OpenID Connect prompt=login)")}}
        self.assertEqual(run_approval(marked(refusal=refusal))[0], [True, True])

    def test_legacy_sign_in_instructions_fail_in_both_error_formats(self):
        old = "This tool needs a fresh sign-in: sign in again (OpenID Connect max_age=0)"
        for reply in ({"error": {"code": -32001, "message": old}},
                      {"isError": True, "content": [{"type": "text", "text": old}]}):
            with self.subTest(reply=reply):
                self.assertEqual(run_approval(marked(refusal=reply))[0], [True, False])

    def test_mixed_sign_in_instructions_fail_even_in_separate_text_blocks(self):
        current = "This tool needs a fresh sign-in: sign in again (OpenID Connect prompt=login)"
        old = "Alternatively, sign in with max_age=0."
        for reply in ({"error": {"code": -32001, "message": current + " " + old}},
                      {"isError": True, "content": [{"type": "text", "text": current + " " + old}]},
                      {"isError": True, "content": [{"type": "text", "text": current},
                                                    {"type": "text", "text": old}]}):
            with self.subTest(reply=reply):
                self.assertEqual(run_approval(marked(refusal=reply))[0], [True, False])

    def test_a_marked_tool_that_answers_fails(self):
        results, out = run_approval(marked(refusal=None))
        self.assertEqual(results, [True, False])
        self.assertIn("not refused", out)

    def test_another_error_is_not_the_refusal(self):
        other = {"isError": True, "content": [{"type": "text", "text": "Tool get-env not found"}]}
        self.assertEqual(run_approval(marked(refusal=other))[0], [True, False])

    def test_a_refusal_with_the_server_down_fails(self):
        results, out = run_approval(marked(echo=False))
        self.assertEqual(results, [True, False])
        self.assertIn("control not served", out)

    def test_a_hidden_marked_tool_fails_the_listing(self):
        self.assertEqual(run_approval(marked(list_get_env=False))[0], [False, True])

    def test_the_refusal_needs_a_token_without_auth_time(self):
        results, out = run_approval(marked(refusal=TOOL_REFUSAL), auth_time=True)
        self.assertFalse(results[1])
        self.assertIn("but the token has auth_time", out)

    def test_a_gateway_that_answers_nothing_fails_both(self):
        results, _ = run_approval(lambda g, url, headers: (503, {}, "upstream unavailable"))
        self.assertEqual(results, [False, False])


COMPANY_LOGIN = '<form id="kc-form-login" action="https://auth.lab.example.invalid/realms/acme/login-actions/authenticate?x=1&amp;y=2">'


def company(asks_again=True, password="right", auth_time=True, refusal=TOOL_REFUSAL,
            refresh="ok", expired_refusal=TOOL_REFUSAL, echo=True, realm="acme", second_realm=None, reuse_seconds=0):
    """The identity provider and the marked test server, for a person at company acme. `asks_again`
    off: the company keeps its session and auth_time on a second prompt=login sign-in."""
    state = {"signed_in": False, "signed_at": None}
    tools = marked(refusal=refusal, echo=echo)

    def fetch_for(g):
        def fetch(url, form=None):
            if "/realms/mcp/protocol/openid-connect/auth?" in url:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query, keep_blank_values=True)
                assert query.get("prompt") == ["login"] and "max_age" not in query
                assert query.get("kc_idp_hint") == ["acme"]
                if state["signed_in"] and (not asks_again or g.now - state["signed_at"] < reuse_seconds):
                    return 302, {"location": "http://localhost:53682/callback?code=c"}, ""
                name = (second_realm or realm) if state["signed_in"] else realm
                return 200, {}, COMPANY_LOGIN.replace("/realms/acme/", f"/realms/{name}/")
            if f"/realms/{realm}/login-actions/authenticate" in url:
                assert "&amp;" not in url, url
                if form != {"username": "worker", "password": password}:
                    return 200, {}, COMPANY_LOGIN
                state["signed_in"], state["signed_at"] = True, int(g.now)
                return 302, {"location": "http://localhost:53682/callback?code=c&state=s"}, ""
            return 404, {}, ""
        return fetch

    def answer(g, url, headers):
        if url.endswith("/protocol/openid-connect/token"):
            is_refresh = isinstance(g.data, dict) and g.data.get("grant_type") == "refresh_token"
            if is_refresh:
                assert g.data["client_id"] == "mcp-clients" and g.data["resource"] == g.mcp
                assert g.data["refresh_token"] == f"fixture-{state['signed_at']}"
                if refresh == "failed":
                    return 400, {}, "{}"
            body = {"sub": "p", "aud": g.mcp, "exp": int(g.now) + 300}
            if is_refresh and refresh == "expired":
                body["exp"] = int(g.now) - 1
            if auth_time:
                body["auth_time"] = int(g.now) if is_refresh and refresh == "renewed" else state["signed_at"]
                if is_refresh and refresh == "missing-time":
                    del body["auth_time"]
            tok = f"{acceptance.b64({'alg': 'RS256'})}.{acceptance.b64(body)}.{SIG}"
            if not is_refresh:
                state["original"] = tok
            elif refresh == "same":
                tok = state["original"]
            elif refresh == "invalid":
                tok = "invalid"
            elif refresh == "non-object":
                tok = f"fixture.{acceptance.b64([])}.fixture"
            response = {"access_token": tok}
            if refresh != "missing":
                response["refresh_token"] = f"fixture-{state['signed_at']}"
            return 200, {}, json.dumps(response)
        tok = headers.get("authorization", "").removeprefix("Bearer ")
        if json.loads(g.data or "{}").get("params", {}).get("name") == "get-env" and "auth_time" in acceptance.claims(tok):
            msg = json.loads(g.data)
            if g.now - acceptance.claims(tok)["auth_time"] > 60 and expired_refusal is not None:
                return 200, {}, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": expired_refusal})
            return 200, {}, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": (
                refusal if refusal is not TOOL_REFUSAL and refusal is not None else
                {"content": [{"type": "text", "text": "{}"}]})})
        return tools(g, url, headers)
    return fetch_for, answer


def run_sign_in(fetch_for, answer, person=("acme", "worker", "right"), **options):
    g = Fake(answer)
    g.browser = lambda: fetch_for(g)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        acceptance.approval_with_sign_in(g, person, **options)
    return g, out.getvalue()


class ApprovalSignInTest(unittest.TestCase):
    def test_a_fresh_sign_in_is_served_and_prompt_login_asks_again(self):
        g, out = run_sign_in(*company())
        self.assertEqual(g.results, [True, True], out)
        self.assertEqual(g.slept, [1.5])

    def test_without_a_test_user_it_is_reported_as_not_run(self):
        for person in ((None, None, None), ("acme", "worker", None), ("acme", "worker", "")):
            g, out = run_sign_in(*company(), person=person)
            self.assertEqual((g.results, g.not_run), ([], ["fresh sign-in"]))
            self.assertIn("NOT RUN", out)

    def test_a_company_that_does_not_ask_again_fails(self):
        g, out = run_sign_in(*company(asks_again=False))
        self.assertEqual(g.results, [True, False], out)
        self.assertIn("auth_time not renewed", out)

    def test_a_wrong_password_fails_and_is_named(self):
        g, out = run_sign_in(*company(password="other"))
        self.assertEqual(g.results, [False, False])
        self.assertIn("wrong username or password", out)
        self.assertNotIn("right", out.replace("served", ""))

    def test_a_token_without_auth_time_fails(self):
        g, out = run_sign_in(*company(auth_time=False))
        self.assertFalse(g.results[0])
        self.assertIn("auth_time missing or old", out)

    def test_a_gateway_that_refuses_a_fresh_sign_in_fails(self):
        g, out = run_sign_in(*company(refusal={"isError": True, "content": [{"type": "text", "text": (
            "This tool needs a fresh sign-in")}]}))
        self.assertFalse(g.results[0])
        self.assertIn("refused", out)

    def test_full_check_uses_the_company_issuer_and_observes_expiry(self):
        issuer = f"https://auth.{DOMAIN}/realms/partner"
        g, out = run_sign_in(*company(realm="partner"), window=60, issuer=issuer)
        self.assertEqual(g.results, [True, True, True], out)
        self.assertEqual(g.slept, [1.5, 60.5])

    def test_a_prompt_only_after_browser_expiry_is_not_a_repeat_confirmation(self):
        g, out = run_sign_in(*company(reuse_seconds=30), window=60)
        self.assertEqual(g.results, [True, False], out)
        self.assertEqual(g.slept, [1.5])

    def test_platform_prompt_is_not_company_confirmation(self):
        g, out = run_sign_in(*company(second_realm="mcp"))
        self.assertEqual(g.results, [True, False], out)
        self.assertIn("unexpected sign-in provider", out)

    def test_only_a_nonempty_tool_text_confirms_the_fresh_call(self):
        for result in ({}, {"content": []}, {"content": [{"type": "text", "text": " "}]}):
            with self.subTest(result=result):
                g, out = run_sign_in(*company(refusal=result))
                self.assertFalse(g.results[0], out)

    def test_refresh_must_preserve_sign_in_and_show_a_specific_refusal_with_a_working_control(self):
        failures = ("failed", "expired", "missing", "renewed", "missing-time", "same", "invalid", "non-object")
        cases = [{"refresh": reason} for reason in failures]
        cases.extend([{"expired_refusal": None}, {"expired_refusal": {"isError": True}}, {"echo": False}])
        for options in cases:
            with self.subTest(options=options):
                g, out = run_sign_in(*company(**options), window=60)
                self.assertEqual(g.results[1:], [True, False], out)
                self.assertNotIn("fixture", out)

    def test_undecodable_token_responses_record_failure_without_printing_the_body(self):
        for grant in ("authorization_code", "refresh_token"):
            with self.subTest(grant=grant):
                fetch_for, answer = company()
                g = Fake(answer)
                g.browser = lambda: fetch_for(g)
                fixture_http = g.http

                def http(url, data=None, headers=None, method=None):
                    if isinstance(data, dict) and data.get("grant_type") == grant:
                        return acceptance.Gateway.http(g, url, data, headers, method)
                    return fixture_http(url, data, headers, method)

                g.http = http
                response = mock.MagicMock(status=200, headers={})
                response.read.return_value = b"fixture-marker\xff"
                with mock.patch.object(g.opener, "open") as opened, contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    opened.return_value.__enter__.return_value = response
                    acceptance.approval_with_sign_in(g, ("acme", "worker", "right"), window=60)
                self.assertTrue(opened.called)
                self.assertEqual(g.results, [False, False] if grant == "authorization_code" else [True, True, False])
                self.assertIn("invalid response encoding", out.getvalue())
                self.assertNotIn("fixture-marker", out.getvalue() + err.getvalue())
                self.assertNotIn("Traceback", out.getvalue() + err.getvalue())

    def test_incomplete_full_check_stops_before_contacting_the_gateway(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(acceptance, "Gateway") as gateway:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                acceptance.main(["--approval-window", "60", "--company-issuer", f"https://auth.{DOMAIN}/realms/acme"])
            self.assertEqual(caught.exception.code, 2)
            gateway.assert_not_called()

    def test_full_window_bounds_and_optional_smoke_exit(self):
        env = {"MCP_SMOKE_SECRET": "x", "APPROVAL_COMPANY": "acme", "APPROVAL_USERNAME": "worker",
               "APPROVAL_PASSWORD": "pw"}
        args = ["--domain", DOMAIN, "--user-requests", "5", "--user-burst", "10", "--message-bytes", "1000"]
        full = args + ["--company-issuer", f"https://auth.{DOMAIN}/realms/acme", "--approval-window"]
        with mock.patch.dict(os.environ, env, clear=True), contextlib.ExitStack() as stack:
            for fn in ("discovery", "sign_in", "let_through", "approval", "refuse", "limits", "shared_count"):
                stack.enter_context(mock.patch.object(acceptance, fn))
            with mock.patch.object(acceptance, "approval_with_sign_in") as signed:
                for window in ("59", "3601"):
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                        acceptance.main(full + [window])
                    self.assertEqual(caught.exception.code, 2)
                signed.assert_not_called()
                for window in ("60", "3600"):
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(acceptance.main(full + [window]), 0)
                    self.assertEqual(signed.call_args.args[2], int(window))
            del os.environ["APPROVAL_USERNAME"]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(acceptance.main(args), 0)
            self.assertIn("NOT RUN", out.getvalue())

    def test_full_check_rejects_the_platform_realm_and_an_incomplete_result(self):
        env = {"MCP_SMOKE_SECRET": "x", "APPROVAL_COMPANY": "acme", "APPROVAL_USERNAME": "worker",
               "APPROVAL_PASSWORD": "pw"}
        args = ["--domain", DOMAIN, "--user-requests", "5", "--user-burst", "10",
                "--message-bytes", "1000", "--approval-window", "300", "--company-issuer"]
        with mock.patch.dict(os.environ, env, clear=True), contextlib.ExitStack() as stack:
            for fn in ("discovery", "sign_in", "let_through", "approval", "refuse", "limits", "shared_count"):
                stack.enter_context(mock.patch.object(acceptance, fn))
            def skipped(g, person, window, issuer):
                self.assertEqual((window, issuer), (300, f"https://auth.{DOMAIN}/realms/partner"))
                g.not_run.append("fresh sign-in")
            stack.enter_context(mock.patch.object(acceptance, "approval_with_sign_in", skipped))
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                acceptance.main(args + [f"https://auth.{DOMAIN}/realms/mcp"])
            self.assertEqual(caught.exception.code, 2)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(acceptance.main(args + [f"https://auth.{DOMAIN}/realms/partner"]), 1)

    def test_main_reads_the_test_user_from_the_environment(self):
        env = {"MCP_SMOKE_SECRET": "x", "APPROVAL_COMPANY": "acme", "APPROVAL_USERNAME": "worker",
               "APPROVAL_PASSWORD": "pw"}
        with mock.patch.object(acceptance, "approval_with_sign_in") as signed, \
                mock.patch.object(acceptance, "limits"), mock.patch.object(acceptance, "shared_count"), \
                mock.patch.object(acceptance, "discovery"), mock.patch.object(acceptance, "sign_in"), \
                mock.patch.object(acceptance, "let_through"), mock.patch.object(acceptance, "refuse"), \
                mock.patch.object(acceptance, "approval"), mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(io.StringIO()):
            acceptance.main(["--domain", DOMAIN, "--user-requests", "5", "--user-burst", "10",
                             "--message-bytes", "1000"])
        self.assertEqual(signed.call_args.args[1], ("acme", "worker", "pw"))


LIMITS = {"user_requests_per_second": 5, "user_burst": 10, "message_bytes": 1000}
REFUSED = ('{"jsonrpc":"2.0","id":1,"error":{"code":-32003,"message":"rate limit exceeded",'
           '"data":{"limit":15,"remaining":0,"retryAfterSeconds":1}}}')


def limited(size=True, refill=True, allowance=15, refuse_with=REFUSED, refill_after=1):
    """A gateway with one bucket of `allowance` calls that refills fully `refill_after` seconds after
    its first refusal, refusing a body larger than LIMITS' message_bytes with 413."""
    state = {"left": allowance, "since": None}

    def answer(g, url, headers):
        if size and len(g.data or "") > LIMITS["message_bytes"]:
            return 413, {}, "request body too large"
        if refill and state["since"] is not None and g.clock() - state["since"] >= refill_after:
            state["left"], state["since"] = allowance, None
        if state["left"] > 0:
            state["left"] -= 1
            return 200, {}, SERVED
        state["since"] = state["since"] or g.clock()
        return 200, {}, refuse_with
    return answer


def run_limits(answer, rounds=None):
    g = Fake(answer)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        acceptance.limits(g, LIMITS, rounds)
    return g.results, out.getvalue()


class LimitsTest(unittest.TestCase):
    def test_an_honest_limited_gateway_passes(self):
        results, out = run_limits(limited())
        self.assertEqual(results, [True, True, True], out)

    def test_a_connection_closed_on_a_large_body_fails_without_stopping_the_run(self):
        inner = limited()

        def answer(g, url, headers):
            if len(g.data or "") > LIMITS["message_bytes"]:
                raise ConnectionResetError("closed")
            return inner(g, url, headers)
        results, out = run_limits(answer)
        self.assertEqual(results, [False, True, True], out)
        self.assertIn("connection closed", out)

    def test_a_gateway_without_a_size_limit_fails_the_size_check(self):
        self.assertEqual(run_limits(limited(size=False))[0][0], False)

    def test_a_gateway_without_a_rate_limit_fails_after_a_bounded_number_of_calls(self):
        results, out = run_limits(lambda g, url, headers: (200, {}, SERVED), rounds=50)
        self.assertEqual(results[1:], [False, False], out)
        self.assertIn("served 50 first, then no refusal", out)

    def test_refusing_before_the_burst_is_used_fails(self):
        self.assertEqual(run_limits(limited(allowance=3))[0][1], False)

    def test_a_refusal_without_a_retry_time_fails(self):
        plain = '{"jsonrpc":"2.0","id":1,"error":{"code":-32003,"message":"rate limit exceeded"}}'
        self.assertEqual(run_limits(limited(refuse_with=plain))[0][1], False)

    def test_another_error_is_not_a_rate_limit(self):
        other = '{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"failed to send message"}}'
        self.assertEqual(run_limits(limited(refuse_with=other))[0][1], False)

    def test_a_bucket_that_never_refills_fails_the_last_check(self):
        self.assertEqual(run_limits(limited(refill=False))[0][2], False)

    def test_a_refusal_by_the_shared_count_is_waited_out(self):
        # The shared count refills when its minute turns, and says so in retryAfterSeconds.
        shared = REFUSED.replace('"retryAfterSeconds":1', '"retryAfterSeconds":45')
        results, out = run_limits(limited(refuse_with=shared, refill_after=45))
        self.assertEqual(results, [True, True, True], out)
        self.assertIn("served after 45s", out)

    def test_a_longer_retry_time_is_waited_for_a_minute_at_most(self):
        endless = REFUSED.replace('"retryAfterSeconds":1', '"retryAfterSeconds":3600')
        g = Fake(limited(refuse_with=endless, refill_after=61))
        with contextlib.redirect_stdout(io.StringIO()):
            acceptance.limits(g, LIMITS)
        self.assertEqual(g.results, [True, True, True])
        self.assertEqual(g.slept, [61])

    def test_without_a_refusal_the_calls_stop_after_two_windows(self):
        calls = []

        def answer(gw, url, headers):
            calls.append(gw.now)
            gw.advance(0.125)
            return 200, {}, SERVED
        g = Fake(answer)
        start = g.now
        with contextlib.redirect_stdout(io.StringIO()) as out:
            acceptance.limits(g, LIMITS)
        self.assertEqual(g.results[1:], [False, False], out.getvalue())
        # Two calls before the loop and one after it; the loop runs for 130 seconds at 0.125 s a call.
        self.assertEqual(len(calls) - 3, 1040)
        self.assertLess(calls[-2] - start, acceptance.LIMIT_SECONDS + 1)
        self.assertIn("then no refusal; calls must come faster than", out.getvalue())

    def test_a_refusal_by_the_shared_count_is_named(self):
        shared = REFUSED.replace('"limit":15', '"limit":310')
        results, out = run_limits(limited(refuse_with=shared))
        self.assertEqual(results, [True, True, True], out)
        self.assertIn("refused by the shared count", out)
        self.assertIn("refused by a replica's bucket", run_limits(limited())[1])

    def test_only_a_well_formed_refusal_counts(self):
        good = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32003, "data": {"retryAfterSeconds": 1, "limit": 3}}}
        self.assertEqual(acceptance.refusal(200, good), (1, 3))
        bad = [(429, good), (200, None), (200, {"error": "rate limit"}), (200, {"error": {"code": -32003, "data": "x"}}),
               (200, {"error": {"code": -32003, "data": {"retryAfterSeconds": True}}}),
               (200, {"error": {"code": -32003, "data": {"retryAfterSeconds": -1}}}),
               (200, {"error": {"code": -32603, "data": {"retryAfterSeconds": 1}}})]
        for status, reply in bad:
            with self.subTest(status=status, reply=reply):
                self.assertIsNone(acceptance.refusal(status, reply))

    def test_a_malformed_refusal_fails_without_a_traceback(self):
        for body in ('{"jsonrpc":"2.0","id":1,"error":"rate limit"}',
                     '{"jsonrpc":"2.0","id":1,"error":{"code":-32003,"data":"later"}}'):
            with self.subTest(body=body):
                results, out = run_limits(limited(refuse_with=body))
                self.assertEqual(results[1:], [False, False], out)

    def test_an_expiring_token_is_renewed_while_the_bucket_empties(self):
        g = Fake(limited(allowance=40))
        g.answer = (lambda inner: lambda gw, url, headers: (gw.advance(0.5), inner(gw, url, headers))[1])(g.answer)
        with contextlib.redirect_stdout(io.StringIO()):
            acceptance.limits(g, dict(LIMITS, user_burst=30))
        self.assertEqual(g.results[1], True)
        self.assertGreater(g.minted, 3)


def ratelimit_service(charge=True, limit=310, turn_after=None, turn_at_call=None, down=False, remaining=None,
                      start=None):
    """The gateway serving every call, and a ratelimit service at RL that keeps one count for the
    acceptance client: each question to /json spends one, and each served call one if the gateway
    `charge`s it. The window turns (the count is whole again) before question `turn_after` + 1, or
    before served call `turn_at_call`; it starts with `start` left; `remaining` replaces what the
    service reports."""
    state = {"left": limit if start is None else start, "asked": [], "calls": 0}

    def answer(g, url, headers):
        if url != RL + "/json":
            state["calls"] += 1
            if state["calls"] == turn_at_call:
                state["left"] = limit
            if charge:
                state["left"] -= 1
            return 200, {}, SERVED
        if down:
            raise ConnectionRefusedError("refused")
        state["asked"].append(json.loads(g.data))
        if turn_after is not None and len(state["asked"]) == turn_after + 1:
            state["left"] = limit
        if state["left"] <= 0:
            # Spent, as the pinned service answers it: 429, OVER_LIMIT, and no limitRemaining.
            return 429, {}, json.dumps({"overallCode": "OVER_LIMIT", "statuses": [{
                "code": "OVER_LIMIT", "currentLimit": {"requestsPerUnit": limit, "unit": "MINUTE"}}]})
        state["left"] -= 1
        reported = state["left"] if remaining is None else remaining
        return 200, {}, json.dumps({"overallCode": "OK", "statuses": [{
            "code": "OK", "currentLimit": {"requestsPerUnit": limit, "unit": "MINUTE"}, "limitRemaining": reported}]})
    return answer, state["asked"]


RL = "http://127.0.0.1:18080"


class SharedCountTest(unittest.TestCase):
    def run_shared(self, answer):
        g = Fake(answer)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            acceptance.shared_count(g, LIMITS, RL, g.token("mcp-smoke"))
        return g.results, out.getvalue()

    def test_a_charged_count_passes_and_asks_for_the_client_s_own_user(self):
        answer, asked = ratelimit_service()
        results, out = self.run_shared(answer)
        self.assertEqual(results, [True], out)
        self.assertIn("309 then 307 of 310 left", out)
        self.assertEqual(asked, 2 * [{"domain": "mcp", "descriptors": [{"entries": [{"key": "user", "value": "s"}]}]}])

    def test_a_count_the_gateway_never_charged_fails_though_the_questions_spend_it(self):
        answer, asked = ratelimit_service(charge=False)
        results, out = self.run_shared(answer)
        self.assertEqual(results, [False], out)
        self.assertIn("307 then 306 of 310 left around a served call", out)
        # 309 then 308 might be a window that turned after the first question: asked once more,
        # then a drop of one is no turned window.
        self.assertEqual(len(asked), 4)

    def test_a_window_that_turns_before_the_call_is_asked_again(self):
        # 309 in the old window, then the call and the second question in a new one: 308, a drop
        # of one that is a whole window less two. Asked again, the drop is two.
        answer, asked = ratelimit_service(turn_at_call=1)
        results, out = self.run_shared(answer)
        self.assertEqual(results, [True], out)
        self.assertIn("307 then 305 of 310 left", out)
        self.assertEqual(len(asked), 4)

    def test_a_spent_window_waits_for_the_next_one(self):
        g = Fake(ratelimit_service(start=0, turn_after=1)[0])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            acceptance.shared_count(g, LIMITS, RL, g.token("mcp-smoke"))
        self.assertEqual(g.results, [True], out.getvalue())
        self.assertEqual(g.slept, [61])

    def test_a_count_without_room_for_the_call_waits_for_the_next_window(self):
        g = Fake(ratelimit_service(start=2, turn_after=1)[0])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            acceptance.shared_count(g, LIMITS, RL, g.token("mcp-smoke"))
        self.assertEqual(g.results, [True], out.getvalue())
        self.assertEqual(g.slept, [61])

    def test_a_window_that_turned_is_asked_again(self):
        answer, asked = ratelimit_service(turn_after=1)
        results, out = self.run_shared(answer)
        self.assertEqual(results, [True], out)
        self.assertEqual(len(asked), 4)

    def test_a_limit_other_than_the_settings_fails(self):
        results, out = self.run_shared(ratelimit_service(limit=600)[0])
        self.assertEqual(results, [False], out)
        self.assertIn("600", out)

    def test_a_count_out_of_range_fails(self):
        for remaining in (-1, 310, True, "300"):
            with self.subTest(remaining=remaining):
                results, out = self.run_shared(ratelimit_service(remaining=remaining)[0])
                self.assertEqual(results, [False], out)

    def test_an_unreachable_service_fails_without_a_traceback(self):
        results, out = self.run_shared(ratelimit_service(down=True)[0])
        self.assertEqual(results, [False], out)
        self.assertIn("cannot read it (ConnectionRefusedError)", out)

    def test_main_asks_the_service_after_the_limits(self):
        with mock.patch.object(acceptance, "limits", return_value="tok") as lim, \
                mock.patch.object(acceptance, "shared_count") as shared, \
                mock.patch.object(acceptance, "discovery"), mock.patch.object(acceptance, "sign_in"), \
                mock.patch.object(acceptance, "let_through"), mock.patch.object(acceptance, "refuse"), \
                mock.patch.object(acceptance, "approval") as approval, \
                mock.patch.dict(os.environ, {"MCP_SMOKE_SECRET": "x"}), \
                contextlib.redirect_stdout(io.StringIO()):
            acceptance.main(["--domain", DOMAIN, "--user-requests", "5", "--user-burst", "10",
                             "--message-bytes", "1000", "--ratelimit-url", RL + "/"])
        self.assertEqual(shared.call_args.args[1:], ({"user_requests_per_second": 5, "user_burst": 10,
                                                      "message_bytes": 1000}, RL, "tok"))
        lim.assert_called_once()
        approval.assert_called_once()


class LimitsFromTest(SettingsFile):
    def limits(self, **flags):
        args = mock.Mock(**{key: flags.get(key) for key in acceptance.LIMIT_FLAGS})
        return acceptance.limits_from(args)

    def test_flags_then_settings(self):
        self.settings("[limits]\nuser_requests_per_second = 5\nuser_burst = 50\nmessage_bytes = 2097152\n")
        self.assertEqual(self.limits(), {"user_requests_per_second": 5, "user_burst": 50, "message_bytes": 2097152})
        self.assertEqual(self.limits(user_burst=7)["user_burst"], 7)

    def test_limits_that_are_not_a_table_count_as_missing(self):
        self.settings('limits = "fast"\n')
        with self.assertRaises(SystemExit) as stop:
            self.limits()
        self.assertIn("no limits.user_requests_per_second", str(stop.exception))

    def test_a_missing_limit_stops_with_its_flag(self):
        self.settings("[limits]\nuser_requests_per_second = 5\nuser_burst = 50\n")
        with self.assertRaises(SystemExit) as stop:
            self.limits()
        self.assertIn("pass --message-bytes", str(stop.exception))

    def test_a_flag_is_read_by_main(self):
        with mock.patch.dict(os.environ, {"MCP_SMOKE_SECRET": "x"}, clear=True), \
                self.assertRaises(SystemExit) as stop:
            acceptance.main(["--domain", DOMAIN, "--user-requests", "5", "--user-burst", "50"])
        self.assertIn("no limits.message_bytes", str(stop.exception))


if __name__ == "__main__":
    unittest.main()
