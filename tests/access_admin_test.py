"""The access module's administrator tools and manifests: the read-only identity client, the policies
that protect a server, and what the service may reach."""
import base64
import copy
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.dirname(os.path.abspath(__file__))]
import rendered  # noqa: E402
from modules.access.admin import client, policy  # noqa: E402
from modules.identity.admin.companies import Failed  # noqa: E402

SECRET = "s" * 40


class FakeKeycloak:
    def __init__(self):
        self.client, self.secret, self.mappers = None, None, []
        self.scopes = {"default": [], "optional": []}
        self.known = {n: {"id": "s-" + n, "name": n} for n in ("basic", "kc-admin-api", "mcp", "offline_access")}
        self.held, self.scoped, self.writes = [], [], []

    def run(self, args, body=None):
        body = copy.deepcopy(body)
        verb, path = args[0], args[1]
        if verb != "get":
            self.writes.append((verb, path))
        parts = path.split("/")
        if verb == "get":
            return json.dumps(self.read(path, args))
        if (verb, path) == ("create", "clients"):
            self.secret, self.mappers = body.pop("secret"), [m | {"id": "m0"} for m in body.pop("protocolMappers")]
            self.scopes = {"default": [self.known[n] for n in body.pop("defaultClientScopes")],
                           "optional": [self.known[n] for n in body.pop("optionalClientScopes")]}
            self.client = body | {"id": "c1"}
        elif (verb, path) == ("update", "clients/c1"):
            self.secret, self.client = body.pop("secret"), body
        elif parts[2:3] in (["default-client-scopes"], ["optional-client-scopes"]):
            kind = parts[2].split("-")[0]
            self.scopes[kind] = [s for s in self.scopes[kind] if s["id"] != parts[3]]
            if verb == "update":
                self.scopes[kind].append(next(s for s in self.known.values() if s["id"] == parts[3]))
        elif parts[2:4] == ["protocol-mappers", "models"]:
            if verb == "delete":
                self.mappers = [m for m in self.mappers if m["id"] != parts[4]]
            else:
                self.mappers.append(body | {"id": f"m{len(self.writes)}"})
        elif parts[2:3] == ["scope-mappings"]:
            self.scoped += body
        elif parts[2:3] == ["role-mappings"]:
            self.held += body
        else:
            raise AssertionError(args)
        return ""

    def read(self, path, args):
        if path == "clients":
            wanted = args[-1].split("=")[1]
            if wanted == client.MANAGER:
                return [{"id": "c9", "clientId": client.MANAGER}]
            return [self.client] if self.client else []
        return {
            "client-scopes": lambda: list(self.known.values()),
            "clients/c1/default-client-scopes": lambda: self.scopes["default"],
            "clients/c1/optional-client-scopes": lambda: self.scopes["optional"],
            "clients/c1/protocol-mappers/models": lambda: self.mappers,
            "clients/c1/client-secret": lambda: {"value": self.secret},
            "clients/c1/service-account-user": lambda: {"id": "u1"},
            "clients/c1/scope-mappings/clients/c9": lambda: self.scoped,
            "clients/c9/roles": lambda: [{"id": "r1", "name": "view-users"}, {"id": "r2", "name": "manage-users"}],
            "users/u1/role-mappings": lambda: {
                "realmMappings": [{"name": "default-roles-mcp"}],
                "clientMappings": {client.MANAGER: {"mappings": self.held}} if self.held else {}},
        }[path]()


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.keycloak = FakeKeycloak()

    def tool(self, command, secret=SECRET, run=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = client.main(["--pod", "p", command], run=run or self.keycloak.run, read=lambda context: secret)
        self.assertNotIn(secret, out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def test_creates_once_and_then_changes_nothing(self):
        self.assertEqual(self.tool("check")[0], 1)
        self.assertEqual(self.tool("apply")[0], 0)
        made = self.keycloak.client
        self.assertTrue(made["serviceAccountsEnabled"])
        for flow in ("publicClient", "standardFlowEnabled", "implicitFlowEnabled", "directAccessGrantsEnabled",
                     "fullScopeAllowed"):
            self.assertIs(made[flow], False, flow)
        self.assertEqual([r["name"] for r in self.keycloak.held], ["view-users"])
        self.keycloak.writes.clear()
        self.assertEqual(self.tool("apply")[0], 0)
        self.assertEqual(self.tool("check")[0], 0)
        self.assertEqual(self.keycloak.writes, [])

    def test_repairs_drift_and_check_reports_it(self):
        self.tool("apply")
        k = self.keycloak

        def drift(change):
            change()
            k.writes.clear()
            self.assertEqual(self.tool("check")[0], 1)
            self.assertEqual(k.writes, [])
            self.assertEqual(self.tool("apply")[0], 0)
            self.assertEqual(self.tool("check")[0], 0)

        drift(lambda: k.client.update(standardFlowEnabled=True, redirectUris=["https://example.invalid/*"]))
        drift(lambda: setattr(k, "secret", "other"))
        drift(lambda: k.scopes.update(default=[k.known["mcp"]], optional=[k.known["offline_access"]]))
        drift(lambda: k.mappers.append({"id": "x", "name": "extra"}))
        drift(lambda: k.held.clear())
        drift(lambda: k.scoped.clear())

    def test_an_added_right_is_reported_not_removed(self):
        self.tool("apply")
        self.keycloak.held.append({"id": "r2", "name": "manage-users"})
        self.keycloak.writes.clear()
        for command in ("check", "apply"):
            code, _, err = self.tool(command)
            self.assertEqual(code, 1)
            self.assertIn("view-users and nothing else", err)
        self.assertFalse([w for w in self.keycloak.writes if w[0] == "delete"])

    def test_an_error_never_shows_the_secret(self):
        def run(args, body=None):
            raise Failed(f"kcadm.sh: {SECRET} refused")
        code, _, err = self.tool("apply", run=run)
        self.assertEqual(code, 1)
        self.assertIn("[the client secret]", err)

    def test_the_secret_is_read_and_checked(self):
        def reply(code, out):
            return mock.patch.object(client.subprocess, "run",
                                     return_value=subprocess.CompletedProcess([], code, out, b"private"))
        good = json.dumps({"data": {"client-secret": base64.b64encode(SECRET.encode()).decode()}}).encode()
        with reply(0, good):
            self.assertEqual(client.read_secret(None), SECRET)
        for code, out in ((1, b""), (0, b"x"), (0, b"{}"), (0, b'{"data":{"client-secret":"c2hvcnQ="}}')):
            with self.subTest(out), reply(code, out), self.assertRaises(Failed) as caught:
                client.read_secret(None)
            self.assertNotIn("private", str(caught.exception))


class PolicyTest(unittest.TestCase):
    def test_the_rule_comes_first_and_the_question_fails_closed(self):
        enforce, ask = policy.render("inventory", "tools")["items"]
        self.assertEqual(enforce["spec"]["targetRefs"][0]["name"], "inventory")
        authorization = enforce["spec"]["backend"]["mcp"]["authorization"]
        self.assertEqual(authorization, {"action": "Require", "policy": {"matchExpressions": [
            "extauthz.tools.all(t, t == string(t)) && mcp.tool.name in (extauthz.tools + [])"]}})
        self.assertEqual(ask["spec"]["targetRefs"][0]["name"], "tools")
        question = ask["spec"]["traffic"]["extAuth"]
        self.assertEqual(question["failureMode"], "FailClosed")
        self.assertNotIn("cache", question)
        self.assertIn('"server": "inventory"', question["http"]["body"])

    def test_no_policy_replaces_another(self):
        made = [i["metadata"]["name"] for backend, route in (("inventory", "tools-inventory"), ("log", "log"),
                                                              ("rule-a", "question-a"), ("a", "rule-a"))
                for i in policy.render(backend, route)["items"]]
        installed = set()
        for module in os.listdir(os.path.join(ROOT, "modules")):
            profile = os.path.join(ROOT, "modules", module, "profiles", "local")
            if os.path.isdir(profile):
                installed |= {d["metadata"]["name"] for d in rendered.render(profile)
                              if d.get("kind") == "AgentgatewayPolicy"}
        self.assertIn("access-log", installed)
        self.assertEqual(len(made), len(set(made)))
        self.assertFalse([n for n in installed if n.startswith(("tool-rule-", "tool-question-"))])

    def test_names_cannot_carry_an_expression(self):
        for name in ('a", "company": "b', "A", "-a", "a-", "", "a" * 55, "a\n"):
            with self.subTest(name), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(policy.main(["--backend=" + name, "--route=r"]), 1)
                self.assertEqual(policy.main(["--backend=b", "--route=" + name]), 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn("expected a lowercase name", err.getvalue())

    def test_the_policies_name_what_the_module_installs(self):
        docs = rendered.render(os.path.join(ROOT, "modules", "access", "profiles", "local"))
        _, ask = policy.render("inventory", "inventory")["items"]
        where = ask["spec"]["traffic"]["extAuth"]["backendRef"]
        service = rendered.find(docs, "Service", where["name"], where["namespace"])
        self.assertIn(where["port"], [p["port"] for p in service["spec"]["ports"]])
        grant = rendered.find(docs, "ReferenceGrant", "agentgateway-access", "access")["spec"]
        self.assertEqual(grant["from"], [{"group": "agentgateway.dev", "kind": "AgentgatewayPolicy",
                                          "namespace": ask["metadata"]["namespace"]}])
        self.assertEqual(grant["to"], [{"group": "", "kind": "Service", "name": "access"}])


class ManifestTest(unittest.TestCase):
    def test_only_the_gateway_asks_and_only_the_collector_reads_the_metrics(self):
        docs = rendered.render(os.path.join(ROOT, "modules", "access", "profiles", "local"))
        network = rendered.find(docs, "NetworkPolicy", "access", "access")["spec"]
        self.assertEqual(network["podSelector"], {"matchLabels": {"app": "access"}})
        self.assertEqual(network["ingress"], [{"from": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "agentgateway-system"}},
            "podSelector": {"matchLabels": {"gateway.networking.k8s.io/gateway-name": "agentgateway-proxy"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}]}, {"from": [{
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "telemetry"}},
                "podSelector": {"matchLabels": {"app": "otel-collector"}}}],
                "ports": [{"protocol": "TCP", "port": 9090}]}])
        # A full volume makes a replica unready, and its alert must still see it.
        service = rendered.find(docs, "Service", "access-metrics", "access")["spec"]
        self.assertIs(service["publishNotReadyAddresses"], True)
        self.assertEqual(service["clusterIP"], "None")

    def test_the_mounted_program_is_the_tested_one(self):
        docs = rendered.render(os.path.join(ROOT, "modules", "access", "profiles", "local"))
        with open(os.path.join(ROOT, "modules", "access", "base", "access.py"), encoding="utf-8") as f:
            self.assertEqual(rendered.find(docs, "ConfigMap", "access-program", "access")["data"]["access.py"], f.read())
        pod = rendered.find(docs, "StatefulSet", "access", "access")["spec"]["template"]["spec"]
        self.assertIs(pod["automountServiceAccountToken"], False)
        settings = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
        self.assertEqual(settings["ACCESS_CLIENT"], client.CLIENT)

    def test_each_replica_keeps_its_records_on_a_volume_of_its_own(self):
        docs = rendered.render(os.path.join(ROOT, "modules", "access", "profiles", "local"))
        self.assertIn("trail.py", rendered.find(docs, "ConfigMap", "access-program", "access")["data"])
        spec = rendered.find(docs, "StatefulSet", "access", "access")["spec"]
        (claim,) = spec["volumeClaimTemplates"]
        container = spec["template"]["spec"]["containers"][0]
        mounts = {m["name"]: m for m in container["volumeMounts"]}
        settings = {e["name"]: e["value"] for e in container["env"]}
        self.assertEqual(mounts[claim["metadata"]["name"]]["mountPath"], settings["ACCESS_AUDIT"])
        self.assertGreater(int(settings["ACCESS_AUDIT_DAYS"]), 0)
        # Flux prunes the namespace with the module otherwise, and the volumes with it.
        self.assertEqual(rendered.find(docs, "Namespace", "access")["metadata"]["annotations"],
                         {"kustomize.toolkit.fluxcd.io/prune": "disabled"})
        self.assertEqual(spec["persistentVolumeClaimRetentionPolicy"], {"whenDeleted": "Retain", "whenScaled": "Retain"})


if __name__ == "__main__":
    unittest.main()
