"""Offline acceptance of signed workload tokens with temporary RSA keys."""
import json
from pathlib import Path
import tempfile
import time
import unittest

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt

from modules.gateway.admin.model_identity import Binding, WorkloadBindings
from modules.gateway.admin.model_route import Scope, ScopeDenied
from modules.gateway.admin.model_verifier import workload_verifier
from platformctl.registry import load


ISSUER = "https://identity.example.invalid/realms/test"
AUDIENCE = "https://models.example.invalid"
SCOPE = Scope("acme", "notes", "test")


def signing_key(kid):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    return private, {name: public[name] for name in ("kty", "n", "e")} | dict(kid=kid, use="sig", alg="RS256")


class WorkloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.first = signing_key("first")
        cls.second = signing_key("second")

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()), "keys.json")
        self.now = int(time.time())
        self.keys = workload_verifier(self.path, issuer=ISSUER, audience=AUDIENCE)
        book = load(Path(__file__).resolve().parents[3] / "config" / "registry.example.toml")
        binding = Binding("worker-1", "notes-client", SCOPE)
        self.auth = WorkloadBindings(book, [binding], verify=self.keys, issuer=ISSUER, audience=AUDIENCE)

    def publish(self, age, *entries):
        snapshot = dict(issuer=ISSUER, refreshed_at=self.now - age, keys=entries)
        self.path.write_text(json.dumps(snapshot), encoding="utf-8")
        return self.keys.refresh()

    def token(self, pair, **changes):
        claims = dict(iss=ISSUER, aud=AUDIENCE, azp="notes-client", company="acme",
                      sub="worker-1", iat=self.now - 60, exp=self.now + 300, typ="Bearer", kind="workload")
        return jwt.encode(claims | changes, pair[0], algorithm="RS256", headers={"kid": pair[1]["kid"]})

    def test_require_audience_and_a_valid_credential(self):
        with self.assertRaises(ValueError):
            workload_verifier(self.path, issuer=ISSUER, audience="")
        self.assertTrue(self.publish(300, self.first[1]))
        self.assertIsNone(self.auth(None))
        self.assertIsNone(self.auth("invalid"))

    def test_signed_rotation_and_outage(self):
        first, second = self.token(self.first), self.token(self.second)
        self.assertTrue(self.publish(600, self.first[1]))
        self.assertEqual(self.auth(first), SCOPE)
        self.assertIsNone(self.auth(second))
        self.assertTrue(self.publish(300, self.first[1], self.second[1]))
        self.assertEqual(self.auth(first), SCOPE)
        self.assertEqual(self.auth(second), SCOPE)
        self.assertTrue(self.publish(60, self.second[1]))
        self.path.unlink()
        self.assertFalse(self.keys.refresh())
        self.assertIsNone(self.auth(first))
        self.assertEqual(self.auth(second), SCOPE)

    def test_token_validity_and_authorization(self):
        self.assertTrue(self.publish(300, self.first[1]))
        self.assertEqual(self.auth(self.token(self.first, aud=[AUDIENCE])), SCOPE)
        for changes in (dict(iss="other"), dict(aud="other"), dict(aud=[AUDIENCE, "other"]),
                        dict(kind="human"), dict(typ="ID"), dict(exp=self.now - 10),
                        dict(nbf=self.now + 600), dict(iat=self.now + 60), dict(exp=None)):
            self.assertIsNone(self.auth(self.token(self.first, **changes)))
        with self.assertRaises(ScopeDenied):
            self.auth(self.token(self.first, azp="unbound"))
        # The replacement has a different signing key with the same label.
        self.assertTrue(self.publish(60, dict(self.second[1], kid="first")))
        self.assertIsNone(self.auth(self.token(self.first)))

    def test_invalid_key_updates_preserve_the_previous_set(self):
        self.assertTrue(self.publish(600, self.first[1]))
        public = self.second[1]
        for entry in (self.first[1], dict(public, use="enc"), dict(public, alg="other"),
                      dict(public, kid=""), dict(public, n=""), dict(public, n="AQAB"),
                      dict(public, extra=True)):
            self.assertFalse(self.publish(60, self.first[1], entry))
            self.assertEqual(self.auth(self.token(self.first)), SCOPE)
            self.assertIsNone(self.auth(self.token(self.second)))


if __name__ == "__main__":
    unittest.main()
