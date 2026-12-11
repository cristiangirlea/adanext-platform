"""The gateway acceptance check's own logic, without a cluster: where it reads the domain, and that
an unreachable, open, closed or half-broken gateway fails its checks instead of passing them."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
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
        self.sleep = self.advance
        self.minted = 0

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



LIMITS = {"user_requests_per_second": 5, "user_burst": 10, "message_bytes": 1000}
REFUSED = ('{"jsonrpc":"2.0","id":1,"error":{"code":-32003,"message":"rate limit exceeded",'
           '"data":{"limit":15,"remaining":0,"retryAfterSeconds":1}}}')


def limited(size=True, refill=True, allowance=15, refuse_with=REFUSED):
    """A gateway with one bucket of `allowance` calls that refills fully after a second, refusing a
    body larger than LIMITS' message_bytes with 413."""
    state = {"left": allowance, "since": None}

    def answer(g, url, headers):
        if size and len(g.data or "") > LIMITS["message_bytes"]:
            return 413, {}, "request body too large"
        if refill and state["since"] is not None and g.clock() - state["since"] >= 1:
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
        self.assertIn("no refusal in 50 calls", out)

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

    def test_an_expiring_token_is_renewed_while_the_bucket_empties(self):
        g = Fake(limited(allowance=40))
        g.answer = (lambda inner: lambda gw, url, headers: (gw.advance(0.5), inner(gw, url, headers))[1])(g.answer)
        with contextlib.redirect_stdout(io.StringIO()):
            acceptance.limits(g, dict(LIMITS, user_burst=30))
        self.assertEqual(g.results[1], True)
        self.assertGreater(g.minted, 3)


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
