"""The stand-in company on the identity module's local profile: its realm asks every user for a
password and a one-time password, no client of it takes a password alone, its client accepts only
the mcp realm's broker endpoint for it and holds no secret, and the local render serves it to
browsers while Keycloak calls it on its own Service, trusting no extra CA."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.path.join(ROOT, "modules", "identity", "profiles", "local")
SPEC = importlib.util.spec_from_file_location(
    "identity_companies", os.path.join(ROOT, "modules", "identity", "admin", "companies.py"))
companies = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(companies)

COMPANY = "demo-company"
BROKER = "https://auth.${PLATFORM_DOMAIN}/realms/mcp/broker/demo-company/endpoint"


def realm():
    with open(os.path.join(LOCAL, "demo-company.json"), encoding="utf-8") as f:
        return json.load(f)


class RealmTest(unittest.TestCase):
    def test_the_realm_is_a_company_companies_py_can_link(self):
        r = realm()
        self.assertEqual(r["realm"], COMPANY)
        self.assertTrue(companies.COMPANY.fullmatch(r["realm"]))
        self.assertTrue(r["enabled"])
        self.assertFalse(r["registrationAllowed"])

    def test_every_sign_in_needs_a_password_and_a_one_time_password(self):
        r = realm()
        flows = {f["alias"]: f for f in r["authenticationFlows"]}
        top = flows[r["browserFlow"]]
        self.assertTrue(top["topLevel"])
        steps = {e.get("authenticator") or e.get("flowAlias"): e["requirement"]
                 for e in top["authenticationExecutions"]}
        forms = [name for name in steps if name in flows]
        self.assertEqual(len(forms), 1)
        # Only an existing session (which already passed both) is an alternative to the forms.
        self.assertEqual(steps, {"auth-cookie": "ALTERNATIVE", forms[0]: "ALTERNATIVE"})
        inner = sorted((e["priority"], e["authenticator"], e["requirement"])
                       for e in flows[forms[0]]["authenticationExecutions"])
        self.assertEqual([(a, q) for _, a, q in inner],
                         [("auth-username-password-form", "REQUIRED"), ("auth-otp-form", "REQUIRED")])
        self.assertEqual((r["otpPolicyType"], r["otpPolicyDigits"], r["otpPolicyPeriod"]), ("totp", 6, 30))

    def test_no_client_takes_a_password_alone(self):
        listed = realm()["clients"]
        clients = {c["clientId"]: c for c in listed}
        self.assertEqual(len(clients), len(listed), "a clientId is listed twice")
        # Keycloak's built-in admin-cli allows the password grant unless the realm says otherwise.
        self.assertIn("admin-cli", clients)
        for name, c in clients.items():
            self.assertFalse(c.get("directAccessGrantsEnabled", True), name)
            self.assertFalse(c.get("implicitFlowEnabled", True), name)
        self.assertFalse(clients["admin-cli"]["standardFlowEnabled"])

    def test_the_client_accepts_only_the_broker_and_holds_no_secret(self):
        (client,) = [c for c in realm()["clients"] if c["clientId"] == "platform"]
        self.assertEqual(client["clientId"], "platform")
        self.assertFalse(client["publicClient"])
        self.assertEqual(client["clientAuthenticatorType"], "client-secret")
        self.assertNotIn("secret", client)
        self.assertEqual(client["redirectUris"], [BROKER])
        self.assertEqual(client["webOrigins"], [])
        self.assertEqual(client["attributes"]["pkce.code.challenge.method"], "S256")
        self.assertTrue(client["standardFlowEnabled"])
        for flow in ("implicitFlowEnabled", "directAccessGrantsEnabled", "serviceAccountsEnabled"):
            self.assertFalse(client[flow], flow)

    def test_the_broker_sends_what_the_client_requires(self):
        link = companies.provider(COMPANY, "Demo company", "platform", {
            "issuer": "https://auth.example.invalid/realms/demo-company", "authorizationUrl": "a",
            "tokenUrl": "t", "jwksUrl": "j"}, False)["config"]
        self.assertEqual((link["pkceEnabled"], link["pkceMethod"]), ("true", "S256"))
        self.assertEqual(link["clientAuthMethod"], "client_secret_post")
        self.assertEqual(link["clientSecret"], "${vault.demo-company}")
        self.assertIn("openid", link["defaultScope"].split())


@unittest.skipUnless(shutil.which("kubectl"), "needs kubectl")
class RenderTest(unittest.TestCase):
    """The local render, read as text (no YAML library, no cluster): one document per object."""

    @classmethod
    def setUpClass(cls):
        r = subprocess.run(["kubectl", "kustomize", LOCAL], capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError(r.stderr)
        cls.docs = r.stdout.split("\n---\n")

    def one(self, kind, name):
        found = [d for d in self.docs if re.search(rf"^kind: {kind}$", d, re.M)
                 and re.search(rf"^  name: {re.escape(name)}(-[a-z0-9]{{10}})?$", d, re.M)]
        self.assertEqual(len(found), 1, (kind, name))
        return found[0]

    def test_both_realms_are_imported(self):
        doc = self.one("ConfigMap", "keycloak-realm")
        self.assertEqual(re.findall(r"^  ([\w.-]+\.json): \|", doc, re.M), ["demo-company.json", "realm.json"])
        self.assertIn('"realm": "demo-company"', doc)

    def test_keycloak_trusts_no_extra_ca_and_changes_nothing_in_kube_system(self):
        # Keycloak calls the stand-in on its own Service; a private CA in its trust store would let
        # that CA's certificates stand in for any company's provider (Java ignores name constraints
        # on a trusted root).
        self.assertNotIn("KC_TRUSTSTORE", "\n".join(self.docs))
        self.assertFalse([d for d in self.docs if re.search(r"(?m)^  namespace: kube-system$", d)])

    def test_keycloak_may_call_its_own_http_port(self):
        doc = self.one("NetworkPolicy", "keycloak")
        start = doc.index("\n  ingress:\n")
        http = doc[start:doc.index("- port: 8080", start)]
        self.assertRegex(http, r"- podSelector:\n\s+matchLabels:\n\s+app: keycloak\n")
        # Still only those callers on that port: Traefik, the gateway controller, the dashboards
        # module's Grafana, the access module's service, Keycloak.
        self.assertEqual(http.count("podSelector:"), 5)
        self.assertRegex(http, r"kubernetes.io/metadata.name: dashboards\n\s+podSelector:\n\s+matchLabels:\n\s+app: grafana\n")
        self.assertRegex(http, r"kubernetes.io/metadata.name: access\n\s+podSelector:\n\s+matchLabels:\n\s+app: access\n")

    def test_the_stand_in_realm_is_served(self):
        doc = self.one("Ingress", "keycloak")
        paths = re.findall(r"- backend:\n(?:\s+.*\n)*?\s+path: (\S+)\n\s+pathType: (\w+)", doc)
        self.assertIn(("/realms/demo-company", "Prefix"), paths)
        self.assertIn(("/realms/mcp", "Prefix"), paths)
        self.assertFalse([p for p, _ in paths if p.startswith("/admin")])


if __name__ == "__main__":
    unittest.main()
