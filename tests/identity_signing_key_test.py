"""The rotation probe's own logic, without a cluster: it passes only when the very token the gateway
served was signed with the expected key."""
import base64
import contextlib
import importlib.util
import io
import json
import os
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "signing_key", os.path.join(ROOT, "modules", "identity", "tests", "signing_key.py"))
signing_key = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(signing_key)

SERVED = (200, {}, {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}})


def jwt(header):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc(header)}.{enc({'sub': 'x'})}.c2ln"


class FakeGateway:
    def __init__(self, tok, answer=SERVED):
        self.tok = tok
        self.answer = answer
        self.sent = []

    def token(self, client_id):
        return self.tok

    def rpc(self, tok, method, params=None):
        self.sent.append(tok)
        return self.answer


def probe(g, kid):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        ok = signing_key.probe(g, kid)
    return ok, out.getvalue()


class ProbeTest(unittest.TestCase):
    def test_the_new_key_served_passes(self):
        g = FakeGateway(jwt({"alg": "RS256", "kid": "new"}))
        ok, _ = probe(g, "new")
        self.assertTrue(ok)
        self.assertEqual(g.sent, [g.tok])

    def test_a_token_still_signed_with_the_old_key_fails_even_if_served(self):
        ok, out = probe(FakeGateway(jwt({"alg": "RS256", "kid": "old"})), "new")
        self.assertFalse(ok)
        self.assertIn("FAIL token signed with old, expected new", out)

    def test_the_new_key_refused_by_the_gateway_fails(self):
        ok, out = probe(FakeGateway(jwt({"kid": "new"}), (401, {}, None)), "new")
        self.assertFalse(ok)
        self.assertIn("HTTP 401, not served", out)

    def test_a_json_rpc_error_is_not_served(self):
        err = (200, {}, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "no"}})
        ok, _ = probe(FakeGateway(jwt({"kid": "new"}), err), "new")
        self.assertFalse(ok)

    def test_a_token_without_a_key_id_fails(self):
        ok, _ = probe(FakeGateway(jwt({"alg": "RS256"})), "new")
        self.assertFalse(ok)

    def test_a_token_that_is_not_a_jwt_fails(self):
        for tok in ("not-a-jwt", "%%%.x.y", jwt(["a list"])):
            ok, _ = probe(FakeGateway(tok), "new")
            self.assertFalse(ok, tok)


class MainTest(unittest.TestCase):
    def test_exit_codes(self):
        for kid, code in (("new", 0), ("other", 1)):
            fake = FakeGateway(jwt({"kid": "new"}))
            with mock.patch.dict(os.environ, {"MCP_SMOKE_SECRET": "not-a-secret"}), \
                    mock.patch.object(signing_key.gateway, "Gateway", lambda *a: fake), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(signing_key.main(["--kid", kid, "--domain", "lab.example.invalid"]), code)

    def test_no_secret_stops(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as e:
            signing_key.main(["--kid", "new", "--domain", "lab.example.invalid"])
        self.assertIn("MCP_SMOKE_SECRET", str(e.exception.code))


if __name__ == "__main__":
    unittest.main()
