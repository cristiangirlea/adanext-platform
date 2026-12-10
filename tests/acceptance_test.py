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


class DomainTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
