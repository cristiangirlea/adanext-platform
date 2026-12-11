"""The dashboards module's client tool (modules/dashboards/admin/client.py) against an in-memory
Keycloak: it creates the client as decision 0014 says, repairs every kind of drift, changes nothing
that already matches, `check` only reads, and the client secret never reaches a command line or
any output."""
import base64
import contextlib
import copy
import importlib.util
import io
import json
import os
import subprocess
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location(
    "dashboards_client", os.path.join(ROOT, "modules", "dashboards", "admin", "client.py"))
client = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(client)

SECRET = "s3cr3t-" + "a" * 40
DOMAIN = "example.invalid"


class FakeKeycloak:
    """Enough of the admin API, as kcadm.sh reaches it, for the tool."""

    def __init__(self):
        self.clients = {}
        self.scopes = {"s-basic": "basic", "s-mcp": "mcp", "s-offline": "offline_access"}
        self.calls = []
        self.writes = []
        self.next = 0

    def ident(self):
        self.next += 1
        return f"id{self.next}"

    def scope_list(self, ids):
        return [{"id": i, "name": self.scopes[i]} for i in ids]

    def run(self, args, body=None):
        self.calls.append((list(args), copy.deepcopy(body)))
        verb, path = args[0], args[1]
        if verb != "get":
            self.writes.append((verb, path))
        parts = path.split("/")
        if verb == "get" and path == "clients":
            wanted = [a.split("=", 1)[1] for a in args if a.startswith("clientId=")]
            found = [c["rep"] for c in self.clients.values() if not wanted or c["rep"]["clientId"] == wanted[0]]
            return json.dumps(found)
        if verb == "get" and path == "client-scopes":
            return json.dumps([{"id": i, "name": n} for i, n in self.scopes.items()])
        if verb == "create" and path == "clients":
            cid = self.ident()
            rep = {k: copy.deepcopy(v) for k, v in body.items()
                   if k not in ("secret", "protocolMappers", "defaultClientScopes", "optionalClientScopes")}
            rep["id"] = cid
            byname = {n: i for i, n in self.scopes.items()}
            self.clients[cid] = {
                "rep": rep, "secret": body.get("secret"), "roles": [],
                "mappers": [dict(copy.deepcopy(m), id=self.ident()) for m in body.get("protocolMappers", [])],
                "default": [byname[n] for n in body.get("defaultClientScopes", ["basic", "mcp"])],
                "optional": [byname[n] for n in body.get("optionalClientScopes", ["offline_access"])]}
            return ""
        c = self.clients[parts[1]]
        rest = parts[2:]
        if not rest:
            assert verb == "update"
            c["rep"] = copy.deepcopy({k: v for k, v in body.items() if k != "secret"})
            if "secret" in body:
                c["secret"] = body["secret"]
            return ""
        if rest == ["client-secret"]:
            return json.dumps({"type": "secret", "value": c["secret"]})
        if rest[0] in ("default-client-scopes", "optional-client-scopes"):
            key = "default" if rest[0].startswith("default") else "optional"
            if verb == "get":
                return json.dumps(self.scope_list(c[key]))
            if verb == "delete":
                c[key].remove(rest[1])
            elif verb == "update":
                c[key].append(rest[1])
            return ""
        if rest == ["roles"]:
            if verb == "get":
                return json.dumps(c["roles"])
            c["roles"].append(dict(copy.deepcopy(body), id=self.ident()))
            return ""
        if rest[:2] == ["protocol-mappers", "models"]:
            if verb == "get":
                return json.dumps(c["mappers"])
            if verb == "create":
                c["mappers"].append(dict(copy.deepcopy(body), id=self.ident()))
            elif verb == "update":
                c["mappers"] = [copy.deepcopy(body) if m["id"] == rest[2] else m for m in c["mappers"]]
            elif verb == "delete":
                c["mappers"] = [m for m in c["mappers"] if m["id"] != rest[2]]
            return ""
        raise AssertionError(f"unexpected kcadm.sh {args}")

    def only(self):
        (c,) = self.clients.values()
        return c


def run_main(kc, *argv, secret=SECRET):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = client.main(["--pod", "kc-0", "--domain", DOMAIN, *argv], run=kc.run, read=lambda: secret)
    return code, out.getvalue(), err.getvalue()


class ApplyTest(unittest.TestCase):
    def assert_as_wanted(self, kc):
        self.assertEqual(client.problems(kc.run, DOMAIN, SECRET), [])
        c = kc.only()
        rep = c["rep"]
        self.assertEqual(rep["redirectUris"], [f"https://grafana.{DOMAIN}/login/generic_oauth"])
        self.assertEqual(rep["attributes"]["pkce.code.challenge.method"], "S256")
        self.assertEqual(rep["attributes"]["post.logout.redirect.uris"], f"https://grafana.{DOMAIN}/login")
        for flow in ("implicitFlowEnabled", "directAccessGrantsEnabled", "serviceAccountsEnabled", "publicClient",
                     "fullScopeAllowed", "bearerOnly"):
            self.assertIs(rep[flow], False, flow)
        for grant in ("standard.token.exchange.enabled", "oauth2.device.authorization.grant.enabled",
                      "oidc.ciba.grant.enabled"):
            self.assertEqual(rep["attributes"][grant], "false", grant)
        self.assertIs(rep["standardFlowEnabled"], True)
        self.assertEqual([kc.scopes[s] for s in c["default"]], ["basic"])
        self.assertEqual(c["optional"], [])
        # No role maps to Grafana's Admin, which could create tokens that skip the sign-in.
        self.assertEqual(sorted(r["name"] for r in c["roles"]), ["editor", "viewer"])
        self.assertEqual(sorted(m["name"] for m in c["mappers"]), ["company", "email", "name", "roles", "username"])
        company = [m for m in c["mappers"] if m["name"] == "company"][0]["config"]
        self.assertEqual((company["user.attribute"], company["claim.name"]), ("company", "company"))
        for m in c["mappers"]:
            self.assertEqual(m["config"]["access.token.claim"], "false", m["name"])
            self.assertEqual(m["config"]["id.token.claim"], "true", m["name"])
        self.assertEqual(c["secret"], SECRET)

    def test_a_new_client_is_created_as_wanted(self):
        kc = FakeKeycloak()
        code, out, err = run_main(kc, "apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("created", out)
        self.assert_as_wanted(kc)

    def test_a_second_run_changes_nothing(self):
        kc = FakeKeycloak()
        run_main(kc, "apply")
        kc.writes.clear()
        code, out, _ = run_main(kc, "apply")
        self.assertEqual(code, 0)
        self.assertEqual(kc.writes, [])
        self.assertIn("as wanted", out)

    def test_every_kind_of_drift_is_repaired(self):
        kc = FakeKeycloak()
        run_main(kc, "apply")
        c = kc.only()
        c["rep"]["redirectUris"].append("https://elsewhere.example.invalid/*")
        c["rep"]["directAccessGrantsEnabled"] = True
        c["rep"]["fullScopeAllowed"] = True
        c["rep"]["attributes"]["pkce.code.challenge.method"] = ""
        c["default"].append("s-mcp")
        c["optional"].append("s-offline")
        c["roles"] = [r for r in c["roles"] if r["name"] != "editor"]
        c["mappers"][0]["config"]["access.token.claim"] = "true"
        c["mappers"].append({"id": "stray", "name": "audience", "protocolMapper": "oidc-audience-mapper", "config": {}})
        c["secret"] = "an-old-secret-" + "b" * 30
        c["rep"]["bearerOnly"] = True
        c["rep"]["attributes"]["standard.token.exchange.enabled"] = "true"
        c["rep"]["rootUrl"] = "kept as the realm has it"
        c["rep"]["attributes"]["backchannel.logout.session.required"] = "true"
        self.assertEqual(len(client.problems(kc.run, DOMAIN, SECRET)), 10)
        code, out, err = run_main(kc, "apply")
        self.assertEqual((code, err), (0, ""), out)
        self.assert_as_wanted(kc)
        self.assertEqual(kc.only()["rep"]["rootUrl"], "kept as the realm has it")
        self.assertEqual(kc.only()["rep"]["attributes"]["backchannel.logout.session.required"], "true")
        for said in ("settings and secret set", "client scope mcp removed", "client scope offline_access removed",
                     "role editor created", "mapper username updated", "mapper audience removed"):
            self.assertIn(said, out)

    def test_a_changed_secret_alone_is_set(self):
        kc = FakeKeycloak()
        run_main(kc, "apply")
        kc.only()["secret"] = "an-old-secret-" + "e" * 30
        kc.writes.clear()
        code, out, err = run_main(kc, "apply")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(kc.writes, [("update", f"clients/{kc.only()['rep']['id']}")])
        self.assertEqual(kc.only()["secret"], SECRET)

    def test_a_lost_or_optional_basic_scope_is_reported_and_put_back(self):
        for default, optional in (([], []), ([], ["s-basic"])):
            with self.subTest(default=default, optional=optional):
                kc = FakeKeycloak()
                run_main(kc, "apply")
                kc.only()["default"], kc.only()["optional"] = default, optional
                self.assertEqual(len(client.problems(kc.run, DOMAIN, SECRET)), 1)
                self.assertEqual(run_main(kc, "apply")[0], 0)
                self.assert_as_wanted(kc)

    def test_a_duplicated_mapper_keeps_one(self):
        kc = FakeKeycloak()
        run_main(kc, "apply")
        c = kc.only()
        c["mappers"].append(dict([m for m in c["mappers"] if m["name"] == "roles"][0], id="dup"))
        self.assertIn("client grafana: mapper roles is not as wanted", client.problems(kc.run, DOMAIN, SECRET))
        self.assertEqual(run_main(kc, "apply")[0], 0)
        self.assert_as_wanted(kc)

    def test_another_client_is_never_touched(self):
        kc = FakeKeycloak()
        kc.clients["other"] = {"rep": {"id": "other", "clientId": "grafana-old"}, "secret": "x", "roles": [],
                               "mappers": [], "default": [], "optional": []}
        run_main(kc, "apply")
        self.assertFalse([w for w in kc.writes if "other" in w[1]])
        self.assertEqual(kc.clients["other"]["rep"], {"id": "other", "clientId": "grafana-old"})


class CheckTest(unittest.TestCase):
    def test_check_only_reads_and_reports_each_difference(self):
        kc = FakeKeycloak()
        code, out, err = run_main(kc, "check")
        self.assertEqual(code, 1)
        self.assertIn("no client grafana in realm mcp", err)
        self.assertEqual(kc.writes, [])
        run_main(kc, "apply")
        kc.only()["rep"]["webOrigins"] = ["*"]
        kc.writes.clear()
        code, out, err = run_main(kc, "check")
        self.assertEqual(code, 1)
        self.assertIn("webOrigins is not as wanted", err)
        self.assertEqual(kc.writes, [])

    def test_check_passes_when_all_matches(self):
        kc = FakeKeycloak()
        run_main(kc, "apply")
        self.assertEqual(run_main(kc, "check")[0], 0)

    def test_a_different_secret_is_reported(self):
        kc = FakeKeycloak()
        run_main(kc, "apply")
        code, _, err = run_main(kc, "check", secret="another-" + "c" * 40)
        self.assertEqual(code, 1)
        self.assertIn("its secret differs from the Secret grafana", err)


class SecretTest(unittest.TestCase):
    def test_the_secret_never_reaches_a_command_line_or_any_output(self):
        kc = FakeKeycloak()
        outputs = []
        for argv in (("apply",), ("check",), ("apply",)):
            code, out, err = run_main(kc, *argv)
            outputs += [out, err]
        kc.only()["secret"] = "x" * 40
        outputs += list(run_main(kc, "check")[1:])
        for args, _ in kc.calls:
            self.assertFalse(any(SECRET in a for a in args), args)
        self.assertFalse(any(SECRET in o for o in outputs))

    def kubectl(self, returncode=0, data=None, stderr=""):
        doc = {"data": data} if data is not None else {}
        return mock.patch.object(client.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], returncode, stdout=json.dumps(doc), stderr=stderr))

    def test_the_reader_returns_the_secret(self):
        with self.kubectl(data={"client-secret": base64.b64encode(SECRET.encode()).decode()}) as run:
            self.assertEqual(client.secret_reader(None)(), SECRET)
        self.assertEqual(run.call_args[0][0][-7:], ["-n", "dashboards", "get", "secret", "grafana", "-o", "json"])

    def test_the_reader_refuses_a_missing_short_padded_or_unreadable_secret(self):
        cases = [
            (dict(returncode=1, stderr='secrets "grafana" not found'), "create it first"),
            (dict(data={}), "at least 32 characters"),
            (dict(data={"client-secret": base64.b64encode(b"short").decode()}), "at least 32 characters"),
            (dict(data={"client-secret": base64.b64encode((SECRET + "\n").encode()).decode()}), "line breaks"),
            # JSON would escape these, so an echoed request would show the secret in another form.
            (dict(data={"client-secret": base64.b64encode((SECRET + '"').encode()).decode()}), "letters, digits"),
            (dict(data={"client-secret": base64.b64encode((SECRET + "\\").encode()).decode()}), "letters, digits"),
            (dict(data={"client-secret": base64.b64encode((SECRET + "é").encode()).decode()}), "letters, digits"),
            (dict(data={"client-secret": "not base64!"}), "not readable text"),
            (dict(data={"client-secret": base64.b64encode(b"\xff" * 40).decode()}), "not readable text"),
        ]
        for kwargs, said in cases:
            with self.subTest(said=said), self.kubectl(**kwargs):
                with self.assertRaises(client.Failed) as e:
                    client.secret_reader(None)()
                self.assertIn(said, str(e.exception))

    def test_an_error_that_echoes_the_secret_shows_it_redacted(self):
        kc = FakeKeycloak()
        def echoing(args, body=None):
            if args[0] == "create":
                raise client.Failed(f"kcadm.sh create clients: invalid body {json.dumps(body)}")
            return kc.run(args, body)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = client.main(["--pod", "kc-0", "--domain", DOMAIN, "apply"], run=echoing, read=lambda: SECRET)
        self.assertEqual(code, 1)
        self.assertIn("[the client secret]", err.getvalue())
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())

    def test_kcadm_runs_in_the_pod_against_the_mcp_realm_with_the_body_on_stdin(self):
        done = subprocess.CompletedProcess([], 0, stdout="[]", stderr="")
        with mock.patch.object(client.subprocess, "run", return_value=done) as run:
            client.kcadm("ctx", "kc-0")(["update", "clients/x", "-f", "-"], {"secret": SECRET})
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:9], ["kubectl", "--context", "ctx", "-n", "keycloak", "exec", "-i", "kc-0", "-c"])
        self.assertEqual(cmd[-4:], ["-r", "mcp", "--config", "/tmp/kcadm.config"])
        self.assertNotIn(SECRET, " ".join(cmd))
        self.assertEqual(json.loads(run.call_args[1]["input"]), {"secret": SECRET})

    def test_a_failing_kcadm_says_which_call(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="Resource not found")
        with mock.patch.object(client.subprocess, "run", return_value=failed):
            with self.assertRaises(client.Failed) as e:
                client.kcadm(None, "kc-0")(["get", "clients"])
        self.assertIn("kcadm.sh get clients: Resource not found", str(e.exception))


class ArgumentsTest(unittest.TestCase):
    def test_without_a_domain_it_says_where_to_set_one(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"PLATFORM_DOMAIN": ""}), \
                mock.patch.object(client, "ROOT", os.path.join(ROOT, "tests", "fixtures", "no-such-dir")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = client.main(["--pod", "kc-0", "apply"], run=FakeKeycloak().run, read=lambda: SECRET)
        self.assertEqual(code, 1)
        self.assertIn("no domain: pass --domain", err.getvalue())

    def test_abbreviated_options_are_refused(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            client.main(["--po", "kc-0", "apply"], run=FakeKeycloak().run, read=lambda: SECRET)


if __name__ == "__main__":
    unittest.main()
