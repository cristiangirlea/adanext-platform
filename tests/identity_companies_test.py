"""The company-link tool's own logic, against a fake Keycloak that keeps state: what it asks
Keycloak to store, what it refuses (before writing anything), and that running it again changes
nothing."""
import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import subprocess
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "companies", os.path.join(ROOT, "modules", "identity", "admin", "companies.py"))
companies = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(companies)

ISSUER = "https://login.example.invalid/acme"
DEFAULT_PROFILE = {"attributes": [{"name": "username"}, {"name": "email"},
                                  {"name": "firstName"}, {"name": "lastName"}],
                   "groups": [{"name": "user-metadata"}]}
PROVIDERS = "identity-provider/instances"
FLOW_EXECUTIONS = f"authentication/flows/{companies.FLOW}/executions"


class FakeKeycloak:
    """The kcadm.sh requests the tool makes, answered from in-memory state like Keycloak would."""

    def __init__(self, issuer=ISSUER, page=companies.PAGE):
        self.profile = copy.deepcopy(DEFAULT_PROFILE)
        self.scope_mappers = [{"id": "aud", "name": "mcp-audience"}]
        self.basic_mappers = [{"id": "sub", "name": "sub", "protocolMapper": "oidc-sub-mapper"}]
        self.link_action = {"alias": "idp_link", "name": "Linking Identity Provider", "enabled": True}
        self.flows = []
        self.executions = []
        self.providers = {}
        self.mappers = {}
        self.issuer = issuer
        self.page = page
        self.writes = []
        self.fail_on = None
        self.read_from = None
        self.unreachable = False

    def run(self, args, body=None):
        verb, path = args[0], args[1]
        body = json.loads(json.dumps(body))  # what kcadm.sh receives is a copy, as JSON
        query = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-q")
        # import-config is a POST that only reads the provider's discovery document.
        if verb != "get" and path != "identity-provider/import-config":
            if self.fail_on and self.fail_on(verb, path):
                raise companies.Failed(f"kcadm.sh {verb} {path}: HTTP 500")
            self.writes.append((verb, path, copy.deepcopy(body)))
        if path == "users/profile":
            if verb == "update":
                self.profile = body
            return json.dumps(self.profile)
        if (verb, path) == ("get", "client-scopes"):
            return json.dumps([{"id": "s-basic", "name": "basic"}, {"id": "s-mcp", "name": "mcp"}])
        models = "client-scopes/s-mcp/protocol-mappers/models"
        if path == models:
            if verb == "get":
                return json.dumps(self.scope_mappers)
            self.scope_mappers.append(dict(body, id=f"c{len(self.scope_mappers)}"))
            return ""
        if path.startswith(models + "/") and verb == "update":
            # Keycloak keeps a mapper's stored protocol on update.
            target = path.removeprefix(models + "/")
            for i, mapper in enumerate(self.scope_mappers):
                if mapper["id"] == target:
                    if body["id"] != target:
                        raise AssertionError("mapper ID in body differs from update path")
                    self.scope_mappers[i] = dict(body, protocol=mapper.get("protocol"))
                    return ""
            raise companies.NotFound("no such mapper")
        basic = "client-scopes/s-basic/protocol-mappers/models"
        if path == basic:
            if verb == "get":
                return json.dumps(self.basic_mappers)
            self.basic_mappers.append(dict(body, id=f"b{len(self.basic_mappers)}"))
            return ""
        if path.startswith(basic + "/") and verb == "update":
            self.basic_mappers = [body if m["id"] == body["id"] else m for m in self.basic_mappers]
            return ""
        if path == "authentication/required-actions/idp_link":
            if verb == "update":
                self.link_action = body
            return json.dumps(self.link_action)
        if path == "authentication/flows":
            if verb == "get":
                return json.dumps(self.flows)
            self.flows.append(body)
            return ""
        if path == FLOW_EXECUTIONS:
            if verb == "get":
                if not any(fl["alias"] == companies.FLOW for fl in self.flows):
                    raise companies.NotFound(f"kcadm.sh get {path}: Resource not found for url")
                return json.dumps(self.executions)
            self.executions = [body if e["id"] == body["id"] else e for e in self.executions]
            return ""
        if (verb, path) == ("create", FLOW_EXECUTIONS + "/execution"):
            # Keycloak adds a new execution as DISABLED.
            self.executions.append({"id": f"e{len(self.executions)}", "providerId": body["provider"],
                                    "requirement": "DISABLED"})
            return ""
        if (verb, path) == ("create", "identity-provider/import-config"):
            assert "-o" in args and body["fromUrl"].endswith("/.well-known/openid-configuration")
            self.read_from = body["fromUrl"]
            if self.unreachable:
                raise companies.Failed("kcadm.sh create identity-provider/import-config: [unknown_error]")
            base = self.issuer
            return json.dumps({"issuer": base, "authorizationUrl": base + "/auth",
                               "tokenUrl": base + "/token", "jwksUrl": base + "/certs",
                               "userInfoUrl": base + "/userinfo", "validateSignature": "true"})
        if path == PROVIDERS:
            if verb == "get":
                items = sorted(self.providers.values(), key=lambda p: p["alias"])
                first, most = int(query.get("first", 0)), min(int(query.get("max", 100)), self.page)
                return json.dumps(items[first:first + most])
            if body["alias"] in self.providers:
                raise companies.Failed("HTTP 409 Conflict")
            self.providers[body["alias"]] = body
            return ""
        if path.startswith(PROVIDERS + "/") and path.count("/") == 2:
            alias = path.split("/")[2]
            if verb == "get":
                if alias not in self.providers:
                    raise companies.NotFound(f"kcadm.sh get {path}: Resource not found for url")
                return json.dumps(self.providers[alias])
            self.providers[alias] = body
            return ""
        if path.startswith(PROVIDERS + "/") and "/mappers" in path:
            alias = path.split("/")[2]
            items = self.mappers.setdefault(alias, [])
            if verb == "get":
                return json.dumps(items)
            if verb == "create":
                items.append(dict(body, id=f"m{len(items)}"))
                return ""
            if verb == "update":
                mid = path.split("/")[-1]
                self.mappers[alias] = [body if m["id"] == mid else m for m in items]
                return ""
        raise AssertionError(args)


def link(kc, **kw):
    args = dict(company="acme", issuer=ISSUER, client_id="platform", display_name="Acme")
    args.update(kw)
    lines = []
    companies.link(kc.run, lines.append, **args)
    return lines


def linked(**kw):
    kc = FakeKeycloak(**kw)
    link(kc)
    companies.switch(kc.run, lambda line: None, "acme", True)
    return kc


class PrepareTest(unittest.TestCase):
    def prepare(self, kc):
        companies.prepare(kc.run, lambda line: None)

    def test_adds_the_company_attribute_and_keeps_the_others(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        names = [a["name"] for a in kc.profile["attributes"]]
        self.assertEqual(names, ["username", "email", "firstName", "lastName", "company"])
        self.assertEqual(kc.profile["attributes"][-1]["permissions"],
                         {"view": ["admin", "user"], "edit": ["admin"]})
        self.assertEqual(kc.profile["groups"], DEFAULT_PROFILE["groups"])

    def test_an_installed_realm_gets_the_reserved_name_refused_by_prepare_once(self):
        kc = FakeKeycloak()
        old = copy.deepcopy(companies.COMPANY_ATTRIBUTE)
        old["validations"] = {"pattern": {"pattern": "^[a-z]([a-z0-9-]{0,38}[a-z0-9])?$",
                                          "error-message": "A company is a lowercase name."}}
        kc.profile["attributes"].append(old)
        self.prepare(kc)
        (stored,) = [a for a in kc.profile["attributes"] if a["name"] == "company"]
        self.assertEqual(stored["validations"]["pattern"]["pattern"], "^(?!unknown$)[a-z]([a-z0-9-]{0,38}[a-z0-9])?$")
        kc.writes.clear()
        self.prepare(kc)
        self.assertEqual([w for w in kc.writes if w[1] == "users/profile"], [])

    def test_the_attribute_accepts_the_names_the_tool_accepts(self):
        """Keycloak checks the whole value against this pattern (Java regex; the lookahead reads the
        same in Python), so a user's company is always one the tool could link."""
        pattern = re.compile(companies.COMPANY_ATTRIBUTE["validations"]["pattern"]["pattern"])
        for name in ("acme", "a", "a1", "acme-ltd", "a" * 40, "unknownx", "xunknown", "unknown-ltd", "unknow"):
            self.assertTrue(pattern.fullmatch(name), name)
        for name in ("unknown", "Acme", "1acme", "acme-", "ac_me", "a" * 41, "", "acme.x", "unknown\n"):
            self.assertFalse(pattern.fullmatch(name), name)

    def test_a_company_attribute_users_can_edit_is_corrected_and_never_doubled(self):
        kc = FakeKeycloak()
        kc.profile["attributes"] += [{"name": "company", "permissions": {"edit": ["admin", "user"]}},
                                     {"name": "company"}]
        self.prepare(kc)
        self.assertEqual([a for a in kc.profile["attributes"] if a["name"] == "company"],
                         [companies.COMPANY_ATTRIBUTE])

    def test_the_auth_time_claim_is_added_to_the_basic_scope_corrected_and_never_doubled(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        self.assertEqual([m["name"] for m in kc.basic_mappers], ["sub", "auth_time"])
        self.assertTrue(companies.same(kc.basic_mappers[1], companies.AUTH_TIME_CLAIM))
        kc.basic_mappers[1]["config"]["access.token.claim"] = "false"
        self.prepare(kc)
        self.assertEqual(kc.writes[-1][0:2], ("update", "client-scopes/s-basic/protocol-mappers/models/b1"))
        self.assertTrue(companies.same(kc.basic_mappers[1], companies.AUTH_TIME_CLAIM))
        kc.writes.clear()
        self.prepare(kc)
        self.assertEqual([w for w in kc.writes if "s-basic" in w[1]], [])
        kc.basic_mappers.append(dict(companies.AUTH_TIME_CLAIM, id="b9"))
        kc.writes.clear()
        with self.assertRaisesRegex(companies.Failed, "client scope basic has 2 mappers named auth_time"):
            self.prepare(kc)
        self.assertEqual(kc.writes, [])

    def test_auth_time_protocol_conflict_stops_before_writes_and_rename_preserves_the_mapper(self):
        for protocol in ("saml", None):
            with self.subTest(protocol=protocol):
                kc = FakeKeycloak()
                other = {"id": "external", "name": "auth_time"}
                if protocol:
                    other["protocol"] = protocol
                kc.basic_mappers.append(other)
                before = copy.deepcopy(kc.basic_mappers)
                with self.assertRaisesRegex(companies.Failed, f"client scope basic: mapper auth_time has protocol "
                                            f"{protocol}, not openid-connect; rename or remove .*prepare again"):
                    self.prepare(kc)
                self.assertEqual(kc.writes, [])
                self.assertEqual(kc.basic_mappers, before)

                other["name"] = "external_time"
                preserved = copy.deepcopy(kc.basic_mappers)
                self.prepare(kc)
                self.assertEqual(kc.basic_mappers[:-1], preserved)
                self.assertTrue(companies.same(kc.basic_mappers[-1], companies.AUTH_TIME_CLAIM))
                kc.writes.clear()
                self.prepare(kc)
                self.assertEqual(kc.writes, [])

    def test_the_claim_is_added_to_an_existing_mcp_scope(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        claim = [m for m in kc.scope_mappers if m["name"] == "company"]
        self.assertEqual(len(claim), 1)
        self.assertTrue(companies.same(claim[0], companies.COMPANY_CLAIM))

    def test_a_changed_claim_is_corrected(self):
        for claim in (companies.COMPANY_CLAIM, companies.GROUPS_CLAIM):
            kc = FakeKeycloak()
            self.prepare(kc)
            mapper = [m for m in kc.scope_mappers if m["name"] == claim["name"]][0]
            neighbors = copy.deepcopy([m for m in kc.scope_mappers if m["id"] != mapper["id"]])
            mapper["config"]["claim.name"] = "tenant"
            kc.writes.clear()
            self.prepare(kc)
            target = f"client-scopes/s-mcp/protocol-mappers/models/{mapper['id']}"
            self.assertEqual([(op, path) for op, path, _ in kc.writes], [("update", target)])
            self.assertEqual([m for m in kc.scope_mappers if m["id"] != mapper["id"]], neighbors)
            fixed = [m for m in kc.scope_mappers if m["name"] == claim["name"]]
            self.assertEqual(len(fixed), 1, claim["name"])
            self.assertTrue(companies.same(fixed[0], claim), claim["name"])

    def test_the_groups_claim_is_added_with_full_paths_to_access_tokens_only(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        groups = [m for m in kc.scope_mappers if m["name"] == "groups"]
        self.assertEqual(len(groups), 1)
        self.assertTrue(companies.same(groups[0], companies.GROUPS_CLAIM))
        c = groups[0]["config"]
        self.assertEqual(c["introspection.token.claim"], "true")
        self.assertEqual(companies.GROUPS_CLAIM["protocolMapper"], "oidc-group-membership-mapper")
        self.assertEqual((c["claim.name"], c["full.path"]), ("groups", "true"))
        self.assertEqual((c["access.token.claim"], c["id.token.claim"], c["userinfo.token.claim"]),
                         ("true", "false", "false"))

    def test_a_claim_of_another_mapper_type_is_corrected_in_place(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        mapper = [m for m in kc.scope_mappers if m["name"] == "groups"][0]
        mapper["protocolMapper"] = "oidc-hardcoded-claim-mapper"
        self.prepare(kc)
        fixed = [m for m in kc.scope_mappers if m["name"] == "groups"]
        self.assertEqual([m["id"] for m in fixed], [mapper["id"]])
        self.assertTrue(companies.same(fixed[0], companies.GROUPS_CLAIM))

    def test_a_claim_under_another_protocol_is_refused_before_anything_is_written(self):
        # Keycloak cannot change a stored mapper's protocol, so an update would never repair it.
        for name in ("company", "groups"):
            kc = FakeKeycloak()
            kc.scope_mappers.append({"id": "s1", "name": name, "protocol": "saml"})
            with self.assertRaisesRegex(companies.Failed, f"mapper {name} .*protocol saml.*remove it"):
                self.prepare(kc)
            self.assertEqual(kc.writes, [], name)

    def test_renaming_a_conflicting_mapper_preserves_it_and_allows_preparation(self):
        kc = FakeKeycloak()
        other = {"id": "s1", "name": "groups", "protocol": "saml"}
        kc.scope_mappers.append(other)
        with self.assertRaisesRegex(companies.Failed, "mapper groups .*protocol saml"):
            self.prepare(kc)
        self.assertEqual(kc.writes, [])

        # An administrator resolves the name conflict without deleting the SAML mapper.
        other["name"] = "reporting"
        original = copy.deepcopy(kc.scope_mappers)
        self.prepare(kc)
        self.assertEqual(kc.scope_mappers[:len(original)], original)
        groups, = [m for m in kc.scope_mappers if m["name"] == "groups"]
        self.assertTrue(companies.same(groups, companies.GROUPS_CLAIM))
        models = "client-scopes/s-mcp/protocol-mappers/models"
        self.assertEqual([(op, path) for op, path, body in kc.writes if body == companies.GROUPS_CLAIM],
                         [("create", models)])
        kc.writes.clear()
        self.prepare(kc)
        self.assertEqual(kc.writes, [])

    def test_two_mappers_of_one_claim_are_refused_before_anything_is_written(self):
        for name in ("company", "groups"):
            kc = FakeKeycloak()
            kc.scope_mappers += [{"id": "x1", "name": name}, {"id": "x2", "name": name}]
            with self.assertRaisesRegex(companies.Failed, f"2 mappers named {name}"):
                self.prepare(kc)
            self.assertEqual(kc.writes, [], name)

    def test_self_service_linking_is_switched_off(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        self.assertFalse(kc.link_action["enabled"])
        self.assertEqual(kc.link_action["alias"], "idp_link")

    def test_the_flow_only_creates_unique_users_and_is_required(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        self.assertEqual([f["alias"] for f in kc.flows], [companies.FLOW])
        self.assertTrue(kc.flows[0]["topLevel"])
        self.assertEqual([(e["providerId"], e["requirement"]) for e in kc.executions],
                         [("idp-create-user-if-unique", "REQUIRED")])

    def test_a_second_run_writes_nothing(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        kc.writes.clear()
        self.prepare(kc)
        self.assertEqual(kc.writes, [])

    def test_a_flow_with_another_step_is_refused(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        kc.executions.append({"id": "x", "providerId": "idp-auto-link",
                              "displayName": "Automatically set existing user", "requirement": "ALTERNATIVE"})
        with self.assertRaisesRegex(companies.Failed, "Automatically set existing user"):
            self.prepare(kc)

    def test_the_step_twice_is_refused(self):
        kc = FakeKeycloak()
        self.prepare(kc)
        kc.executions.append(dict(kc.executions[0], id="again"))
        with self.assertRaisesRegex(companies.Failed, "must hold only"):
            self.prepare(kc)

    def test_a_flow_of_that_name_that_is_not_top_level_is_refused(self):
        kc = FakeKeycloak()
        kc.flows.append({"alias": companies.FLOW, "providerId": "basic-flow", "topLevel": False})
        with self.assertRaisesRegex(companies.Failed, "not a top-level basic flow"):
            self.prepare(kc)

    def test_a_subflow_with_that_name_is_refused_before_anything_is_written(self):
        kc = FakeKeycloak()
        real = kc.run

        def run(args, body=None):
            if args[:2] == ["get", FLOW_EXECUTIONS] and not kc.flows:
                return json.dumps([])  # Keycloak finds subflows by alias here
            return real(args, body)
        with self.assertRaisesRegex(companies.Failed, "name of a subflow"):
            companies.prepare(run, lambda line: None)
        self.assertEqual(kc.writes, [])

    def test_an_unfinished_flow_is_completed_then_left_alone(self):
        kc = FakeKeycloak()
        kc.fail_on = lambda verb, path: path.endswith("/execution")
        with self.assertRaises(companies.Failed):
            self.prepare(kc)
        self.assertEqual((len(kc.flows), kc.executions), (1, []))
        kc.fail_on = None
        self.prepare(kc)
        self.assertEqual([(e["providerId"], e["requirement"]) for e in kc.executions],
                         [("idp-create-user-if-unique", "REQUIRED")])
        kc.writes.clear()
        self.prepare(kc)
        self.assertEqual(kc.writes, [])

    def test_an_invalid_existing_flow_is_refused_before_anything_is_written(self):
        kc = FakeKeycloak()
        kc.flows.append({"alias": companies.FLOW, "providerId": "basic-flow", "topLevel": True})
        kc.executions.append({"id": "x", "providerId": "idp-auto-link", "requirement": "REQUIRED"})
        with self.assertRaises(companies.Failed):
            self.prepare(kc)
        self.assertEqual(kc.writes, [])
        self.assertTrue(kc.link_action["enabled"])


class LinkTest(unittest.TestCase):
    def test_the_provider_it_creates_disabled(self):
        kc = FakeKeycloak()
        lines = link(kc)
        p = kc.providers["acme"]
        self.assertFalse(p["enabled"])
        self.assertIn("provider acme: disabled; switch it on with: enable --company acme", lines)
        self.assertEqual(p["providerId"], "oidc")
        self.assertEqual(p["firstBrokerLoginFlowAlias"], companies.FLOW)
        self.assertFalse(p["trustEmail"])
        self.assertFalse(p["storeToken"])
        c = p["config"]
        self.assertEqual(c["issuer"], ISSUER)
        self.assertEqual(c["clientSecret"], "${vault.acme}")
        self.assertEqual((c["validateSignature"], c["useJwksUrl"]), ("true", "true"))
        self.assertEqual((c["pkceEnabled"], c["pkceMethod"]), ("true", "S256"))
        self.assertEqual(c["jwksUrl"], ISSUER + "/certs")
        self.assertEqual(c["passMaxAge"], "true")

    def test_the_company_comes_from_the_link_on_every_sign_in(self):
        kc = FakeKeycloak()
        link(kc)
        company = [m for m in kc.mappers["acme"] if m["name"] == "company"]
        self.assertEqual(len(company), 1)
        self.assertEqual(company[0]["identityProviderMapper"], "hardcoded-attribute-idp-mapper")
        self.assertEqual(company[0]["config"],
                         {"syncMode": "FORCE", "attribute": "company", "attribute.value": "acme"})

    def test_a_user_is_the_company_and_the_providers_subject(self):
        kc = FakeKeycloak()
        link(kc)
        username = [m for m in kc.mappers["acme"] if m["name"] == "username"][0]
        self.assertEqual(username["config"]["template"], "${ALIAS}.${CLAIM.sub}")

    def test_it_prepares_the_realm(self):
        kc = FakeKeycloak()
        link(kc)
        self.assertIn("company", [a["name"] for a in kc.profile["attributes"]])
        self.assertFalse(kc.link_action["enabled"])
        self.assertEqual(len(kc.flows), 1)

    def test_a_second_run_writes_nothing(self):
        kc = linked()
        kc.writes.clear()
        link(kc)
        self.assertEqual(kc.writes, [])

    def test_an_enabled_link_stays_enabled_and_a_disabled_one_disabled(self):
        kc = linked()
        link(kc, display_name="Acme Ltd")
        self.assertTrue(kc.providers["acme"]["enabled"])
        companies.switch(kc.run, lambda line: None, "acme", False)
        link(kc, display_name="Acme")
        self.assertFalse(kc.providers["acme"]["enabled"])

    def test_an_enabled_link_with_a_changed_mapper_must_be_disabled_before_repair(self):
        kc = linked()
        kc.mappers["acme"][0]["config"]["attribute.value"] = "other"
        kc.writes.clear()
        with self.assertRaisesRegex(companies.Failed, "disable it first"):
            link(kc)
        self.assertEqual(kc.writes, [])
        companies.switch(kc.run, lambda line: None, "acme", False)
        link(kc)
        self.assertEqual(kc.mappers["acme"][0]["config"]["attribute.value"], "acme")
        self.assertEqual(len(kc.mappers["acme"]), 2)
        self.assertFalse(kc.providers["acme"]["enabled"])

    def test_a_dropped_discovery_url_is_removed_once(self):
        kc = linked()
        kc.providers["acme"]["config"]["logoutUrl"] = ISSUER + "/logout"
        kc.writes.clear()
        link(kc)
        self.assertEqual([(v, p) for v, p, _ in kc.writes], [("update", "identity-provider/instances/acme")])
        self.assertNotIn("logoutUrl", kc.providers["acme"]["config"])
        kc.writes.clear()
        link(kc)
        self.assertEqual(kc.writes, [])

    def test_an_issuer_inside_another_companys_issuer_list_is_refused(self):
        kc = FakeKeycloak()
        kc.providers["globex"] = {"alias": "globex",
                                  "config": {"issuer": "https://g.example.invalid, " + ISSUER}}
        with self.assertRaisesRegex(companies.Failed, "already linked to globex"):
            link(kc)
        self.assertEqual(kc.writes, [])

    def test_a_company_whose_stored_issuer_is_a_list_is_refused(self):
        kc = linked()
        kc.providers["acme"]["config"]["issuer"] = ISSUER + ",https://g.example.invalid"
        kc.writes.clear()
        with self.assertRaisesRegex(companies.Failed, "is a migration"):
            link(kc)
        self.assertEqual(kc.writes, [])

    def test_a_name_that_is_another_providers_internal_id_is_refused(self):
        kc = linked()
        real = kc.run

        def run(args, body=None):
            if args[:2] == ["get", "identity-provider/instances/a1b2c3d4"]:
                return json.dumps(kc.providers["acme"])
            return real(args, body)
        for on in (False, True):
            with self.assertRaisesRegex(companies.Failed, "internal id"):
                companies.switch(run, lambda line: None, "a1b2c3d4", on)
        self.assertTrue(kc.providers["acme"]["enabled"])

    def test_a_stray_or_doubled_mapper_is_refused_before_anything_is_written(self):
        for stray in ({"id": "x", "name": "tenant", "identityProviderMapper": "oidc-user-attribute-idp-mapper",
                       "config": {"claim": "company", "user.attribute": "company"}},
                      {"id": "y", "name": "company", "identityProviderMapper": "hardcoded-attribute-idp-mapper",
                       "config": {"attribute": "company", "attribute.value": "other"}}):
            kc = linked()
            kc.mappers["acme"].append(stray)
            kc.writes.clear()
            with self.assertRaisesRegex(companies.Failed, "mappers besides its own, or twice"):
                link(kc)
            self.assertEqual(kc.writes, [])

    def test_a_company_cannot_move_to_another_issuer(self):
        kc = linked()
        kc.writes.clear()
        with self.assertRaisesRegex(companies.Failed, "is a migration"):
            link(kc, issuer="https://login.example.invalid/elsewhere")
        self.assertEqual(kc.writes, [])

    def test_one_issuer_serves_one_company(self):
        kc = linked()
        kc.writes.clear()
        with self.assertRaisesRegex(companies.Failed, "already linked to acme"):
            link(kc, company="globex")
        self.assertEqual(kc.writes, [])

    def test_the_issuer_check_reads_every_page(self):
        kc = FakeKeycloak(page=2)
        for i in range(5):
            kc.providers[f"c{i}"] = {"alias": f"c{i}", "config": {"issuer": f"https://x.example.invalid/{i}"}}
        kc.providers["zz"] = {"alias": "zz", "config": {"issuer": ISSUER}}
        with mock.patch.object(companies, "PAGE", 2), self.assertRaisesRegex(companies.Failed, "linked to zz"):
            link(kc)

    def test_a_discovery_document_for_another_issuer_is_refused_before_anything_is_written(self):
        kc = FakeKeycloak(issuer="https://login.example.invalid/other")
        with self.assertRaisesRegex(companies.Failed, "its issuer is"):
            link(kc)
        self.assertEqual(kc.writes, [])

    def test_plain_http_endpoints_are_refused_before_anything_is_written(self):
        kc = FakeKeycloak()
        real = kc.run

        def run(args, body=None):
            out = real(args, body)
            if args[1] == "identity-provider/import-config":
                doc = json.loads(out)
                doc["tokenUrl"] = "http://login.example.invalid/acme/token"
                return json.dumps(doc)
            return out
        with self.assertRaisesRegex(companies.Failed, "no https tokenUrl"):
            companies.link(run, lambda line: None, "acme", ISSUER, "platform", "Acme")
        self.assertEqual(kc.writes, [])

    def test_plain_http_optional_endpoints_are_refused_before_anything_is_written(self):
        for key in companies.OPTIONAL_URLS:
            kc = FakeKeycloak()
            real = kc.run

            def run(args, body=None, key=key):
                out = real(args, body)
                if args[1] == "identity-provider/import-config":
                    doc = json.loads(out)
                    doc[key] = "http://login.example.invalid/acme/" + key
                    return json.dumps(doc)
                return out
            with self.assertRaisesRegex(companies.Failed, f"its {key} is not https"):
                companies.link(run, lambda line: None, "acme", ISSUER, "platform", "Acme")
            self.assertEqual(kc.writes, [], key)

    def test_a_failed_mapper_write_leaves_the_link_disabled_and_a_rerun_completes_it(self):
        kc = FakeKeycloak()
        kc.fail_on = lambda verb, path: path.endswith("/mappers") and verb == "create"
        with self.assertRaises(companies.Failed):
            link(kc)
        self.assertFalse(kc.providers["acme"]["enabled"])
        with self.assertRaisesRegex(companies.Failed, "missing or changed"):
            companies.switch(kc.run, lambda line: None, "acme", True)
        kc.fail_on = None
        link(kc)
        companies.switch(kc.run, lambda line: None, "acme", True)
        self.assertTrue(kc.providers["acme"]["enabled"])

    def test_bad_companies_are_refused_before_anything_is_written(self):
        for bad in ("Acme", "1acme", "acme-", "ac_me", "a" * 41, "", "acme.x", "acmé", "unknown"):
            kc = FakeKeycloak()
            with self.assertRaises(companies.Failed, msg=bad):
                link(kc, company=bad)
            self.assertEqual(kc.writes, [], bad)

    def test_bad_issuers_are_refused_before_anything_is_written(self):
        for bad in ("http://login.example.invalid/acme", "https://", "https://u:p@login.example.invalid",
                    "https://login.example.invalid/acme?x=1", "https://login.example.invalid/a#b",
                    "https://login.example.invalid/a b", "\x01https://login.example.invalid/a",
                    "https://a.example.invalid,https://b.example.invalid", "https://login.example.invalid:0/a",
                    "https://login.example.invalid:99999/a", "https://[::1/a"):
            kc = FakeKeycloak()
            with self.assertRaises(companies.Failed, msg=bad):
                link(kc, issuer=bad)
            self.assertEqual(kc.writes, [], bad)

    def test_bad_client_ids_and_names_are_refused(self):
        for kw in ({"client_id": ""}, {"client_id": "a\nb"}, {"display_name": ""}, {"display_name": "\x7f"}):
            kc = FakeKeycloak()
            with self.assertRaises(companies.Failed, msg=kw):
                link(kc, **kw)
            self.assertEqual(kc.writes, [], kw)


class SameKeycloakTest(unittest.TestCase):
    """--same-keycloak: a company whose provider is a realm of this Keycloak."""
    REALM_ISSUER = "https://auth.example.invalid/realms/demo-company"

    def test_a_public_provider_is_read_at_its_issuer(self):
        kc = FakeKeycloak()
        link(kc)
        self.assertEqual(kc.read_from, ISSUER + "/.well-known/openid-configuration")
        self.assertEqual(kc.providers["acme"]["config"]["tokenUrl"], ISSUER + "/token")

    def test_keycloak_calls_the_realm_on_its_own_service(self):
        kc = FakeKeycloak(issuer=self.REALM_ISSUER)
        link(kc, company="demo-company", issuer=self.REALM_ISSUER, same_keycloak=True)
        service = companies.SERVICE + "/realms/demo-company"
        self.assertEqual(companies.SERVICE, "http://keycloak.keycloak.svc:8080")
        self.assertEqual(kc.read_from, service + "/.well-known/openid-configuration")
        c = kc.providers["demo-company"]["config"]
        self.assertEqual(c["issuer"], self.REALM_ISSUER)
        # Browsers keep the public sign-in URL; only Keycloak's own calls move.
        self.assertEqual(c["authorizationUrl"], self.REALM_ISSUER + "/auth")
        self.assertEqual((c["tokenUrl"], c["jwksUrl"], c["userInfoUrl"]),
                         (service + "/token", service + "/certs", service + "/userinfo"))
        kc.writes.clear()
        link(kc, company="demo-company", issuer=self.REALM_ISSUER, same_keycloak=True)
        self.assertEqual(kc.writes, [])

    def test_only_a_realm_other_than_mcp_and_master_is_accepted(self):
        for bad in (ISSUER, "https://auth.example.invalid/realms/demo-company/x",
                    "https://auth.example.invalid/realms/", "https://auth.example.invalid/realms/mcp",
                    "https://auth.example.invalid/realms/master", "https://auth.example.invalid/"):
            kc = FakeKeycloak(issuer=bad)
            with self.assertRaisesRegex(companies.Failed, "with --same-keycloak", msg=bad):
                link(kc, company="demo-company", issuer=bad, same_keycloak=True)
            self.assertIsNone(kc.read_from, bad)
            self.assertEqual(kc.writes, [], bad)

    def test_the_realm_must_name_the_same_issuer(self):
        kc = FakeKeycloak(issuer="https://auth.example.invalid/realms/other")
        with self.assertRaisesRegex(companies.Failed, "its issuer is"):
            link(kc, company="demo-company", issuer=self.REALM_ISSUER, same_keycloak=True)
        self.assertEqual(kc.writes, [])

    def test_an_endpoint_outside_the_realm_is_refused(self):
        for key in companies.BACK_CHANNEL:
            kc = FakeKeycloak(issuer=self.REALM_ISSUER)
            real = kc.run

            def run(args, body=None, key=key):
                out = real(args, body)
                if args[1] == "identity-provider/import-config":
                    doc = json.loads(out)
                    doc[key] = "https://elsewhere.example.invalid/realms/demo-company/" + key
                    return json.dumps(doc)
                return out
            with self.assertRaisesRegex(companies.Failed, f"its {key} is not under"):
                companies.link(run, lambda line: None, "demo-company", self.REALM_ISSUER, "platform",
                               "Demo", True)
            self.assertEqual(kc.writes, [], key)

    def test_an_unreadable_provider_says_what_to_try(self):
        kc = FakeKeycloak()
        kc.unreachable = True
        with self.assertRaisesRegex(companies.Failed, "could not read .*add --same-keycloak.*unknown_error"):
            link(kc)
        kc = FakeKeycloak(issuer=self.REALM_ISSUER)
        kc.unreachable = True
        with self.assertRaises(companies.Failed) as e:
            link(kc, company="demo-company", issuer=self.REALM_ISSUER, same_keycloak=True)
        self.assertNotIn("add --same-keycloak", str(e.exception))
        self.assertEqual(kc.writes, [])

    def test_main_passes_the_option(self):
        calls = []
        with mock.patch.object(companies, "kcadm", lambda context, pod: None), \
                mock.patch.object(companies, "link", lambda *a: calls.append(a)):
            companies.main(["--pod", "p", "link", "--company", "demo-company", "--issuer", self.REALM_ISSUER,
                            "--client-id", "platform", "--same-keycloak"])
            companies.main(["--pod", "p", "link", "--company", "acme", "--issuer", ISSUER,
                            "--client-id", "platform"])
        self.assertEqual([c[-1] for c in calls], [True, False])


class SwitchTest(unittest.TestCase):
    def test_enable_needs_a_complete_link(self):
        kc = FakeKeycloak()
        link(kc)
        kc.providers["acme"]["config"]["clientSecret"] = "plain"
        with self.assertRaisesRegex(companies.Failed, "not the vault key"):
            companies.switch(kc.run, lambda line: None, "acme", True)
        self.assertFalse(kc.providers["acme"]["enabled"])

    def test_enable_needs_the_providers_flow_and_the_realms(self):
        kc = FakeKeycloak()
        link(kc)
        kc.providers["acme"]["firstBrokerLoginFlowAlias"] = "first broker login"
        with self.assertRaisesRegex(companies.Failed, "first sign-in flow is not"):
            companies.switch(kc.run, lambda line: None, "acme", True)
        link(kc)
        kc.executions[0]["requirement"] = "ALTERNATIVE"
        with self.assertRaisesRegex(companies.Failed, "not required"):
            companies.switch(kc.run, lambda line: None, "acme", True)
        self.assertFalse(kc.providers["acme"]["enabled"])

    def test_enable_needs_max_age_passed_on(self):
        kc = FakeKeycloak()
        link(kc)
        del kc.providers["acme"]["config"]["passMaxAge"]
        with self.assertRaisesRegex(companies.Failed, "does not pass max_age on"):
            companies.switch(kc.run, lambda line: None, "acme", True)
        self.assertFalse(kc.providers["acme"]["enabled"])
        link(kc)
        self.assertEqual(kc.providers["acme"]["config"]["passMaxAge"], "true")
        companies.switch(kc.run, lambda line: None, "acme", True)
        self.assertTrue(kc.providers["acme"]["enabled"])

    def test_enable_needs_a_basic_flow(self):
        kc = FakeKeycloak()
        link(kc)
        kc.flows[0]["providerId"] = "client-flow"
        kc.writes.clear()
        with self.assertRaisesRegex(companies.Failed, "not a top-level basic flow"):
            companies.switch(kc.run, lambda line: None, "acme", True)
        self.assertEqual(kc.writes, [])

    def test_enable_needs_the_secret_in_every_pod(self):
        kc = FakeKeycloak()
        link(kc)
        asked = []

        def missing(company):
            asked.append(company)
            return ["keycloak-b"]
        with self.assertRaisesRegex(companies.Failed, "not readable yet in keycloak-b"):
            companies.switch(kc.run, lambda line: None, "acme", True, missing)
        self.assertEqual(asked, ["acme"])
        self.assertFalse(kc.providers["acme"]["enabled"])
        companies.switch(kc.run, lambda line: None, "acme", True, lambda company: [])
        self.assertTrue(kc.providers["acme"]["enabled"])

    def test_disable_does_not_need_a_complete_link(self):
        kc = linked()
        kc.mappers["acme"] = []
        companies.switch(kc.run, lambda line: None, "acme", False, lambda company: ["all"])
        self.assertFalse(kc.providers["acme"]["enabled"])

    def test_enable_and_disable(self):
        kc = linked()
        self.assertTrue(kc.providers["acme"]["enabled"])
        companies.switch(kc.run, lambda line: None, "acme", False)
        self.assertFalse(kc.providers["acme"]["enabled"])

    def test_the_reserved_name_cannot_be_switched_on_but_an_old_link_can_be_switched_off(self):
        kc = FakeKeycloak()
        kc.providers["unknown"] = {"alias": "unknown", "enabled": True}
        with self.assertRaisesRegex(companies.Failed, "^--company unknown: reserved"):
            companies.switch(kc.run, lambda line: None, "unknown", True)
        self.assertEqual(kc.writes, [])
        companies.switch(kc.run, lambda line: None, "unknown", False)
        self.assertFalse(kc.providers["unknown"]["enabled"])

    def test_disabling_the_reserved_name_without_a_provider_says_there_is_none(self):
        with self.assertRaisesRegex(companies.Failed, "^no provider named unknown to disable$"):
            companies.switch(FakeKeycloak().run, lambda line: None, "unknown", False)

    def test_an_unknown_company_is_refused(self):
        with self.assertRaisesRegex(companies.Failed, "has no provider"):
            companies.switch(FakeKeycloak().run, lambda line: None, "acme", True)


class ListTest(unittest.TestCase):
    def test_lists_each_company_and_flags_a_provider_without_one(self):
        kc = linked()
        kc.providers["stray"] = {"alias": "stray", "enabled": False, "config": {"issuer": "https://x.example.invalid"}}
        lines = []
        kc.writes.clear()
        companies.listing(kc.run, lines.append)
        self.assertEqual(lines, [f"acme: company=acme, enabled, issuer {ISSUER}",
                                 "stray: company=NOT LINKED (0 company mappers), disabled, issuer "
                                 "https://x.example.invalid, max_age NOT PASSED ON"])
        self.assertEqual(kc.writes, [])


class RealmTest(unittest.TestCase):
    """realm.json carries the company into the gateway's tokens on a fresh import; prepare does the
    same on an existing realm, with the same mapper."""

    def test_the_mcp_scope_holds_the_tools_company_claim(self):
        with open(os.path.join(ROOT, "modules", "identity", "base", "realm.json"), encoding="utf-8") as f:
            realm = json.load(f)
        scope = [s for s in realm["clientScopes"] if s["name"] == "mcp"][0]
        self.assertEqual([m for m in scope["protocolMappers"] if m["name"] == "company"],
                         [companies.COMPANY_CLAIM])

    def test_the_mcp_scope_holds_the_tools_groups_claim(self):
        with open(os.path.join(ROOT, "modules", "identity", "base", "realm.json"), encoding="utf-8") as f:
            realm = json.load(f)
        scope = [s for s in realm["clientScopes"] if s["name"] == "mcp"][0]
        self.assertEqual([m for m in scope["protocolMappers"] if m["name"] == "groups"],
                         [companies.GROUPS_CLAIM])

    def test_the_basic_scope_holds_the_tools_auth_time_claim(self):
        with open(os.path.join(ROOT, "modules", "identity", "base", "realm.json"), encoding="utf-8") as f:
            realm = json.load(f)
        scope = [s for s in realm["clientScopes"] if s["name"] == "basic"][0]
        self.assertEqual([m for m in scope["protocolMappers"] if m["name"] == "auth_time"],
                         [companies.AUTH_TIME_CLAIM])
        mapper = companies.AUTH_TIME_CLAIM
        self.assertEqual(mapper["protocolMapper"], "oidc-usersessionmodel-note-mapper")
        self.assertEqual(mapper["config"]["user.session.note"], "AUTH_TIME")
        self.assertEqual(mapper["config"]["claim.name"], "auth_time")
        self.assertEqual(mapper["config"]["jsonType.label"], "long")
        self.assertEqual(mapper["config"]["access.token.claim"], "true")
        self.assertEqual(mapper["config"]["id.token.claim"], "true")
        self.assertEqual(mapper["config"]["introspection.token.claim"], "true")

    def test_no_client_takes_a_password_alone(self):
        # Keycloak's built-in admin-cli allows the password grant unless the realm declares it.
        with open(os.path.join(ROOT, "modules", "identity", "base", "realm.json"), encoding="utf-8") as f:
            listed = json.load(f)["clients"]
        clients = {c["clientId"]: c for c in listed}
        self.assertEqual(len(clients), len(listed), "a clientId is listed twice")
        self.assertIn("admin-cli", clients)
        for name, c in clients.items():
            self.assertIs(c.get("directAccessGrantsEnabled"), False, name)
            self.assertIs(c.get("implicitFlowEnabled"), False, name)
        cli = clients["admin-cli"]
        self.assertEqual((cli["standardFlowEnabled"], cli["serviceAccountsEnabled"]), (False, False))


class VaultCheckTest(unittest.TestCase):
    def fake_run(self, readable, listed=True):
        pods = {"items": [{"metadata": {"name": n}} for n in ("keycloak-a", "keycloak-b")]}

        def run(cmd, **kw):
            if "get" in cmd:
                return subprocess.CompletedProcess(cmd, 0 if listed else 1, stdout=json.dumps(pods), stderr="")
            pod = cmd[cmd.index("exec") + 1]
            path = "/opt/keycloak/vault/mcp_acme"
            self.assertEqual(cmd[-6:], ["test", "-r", path, "-a", "-s", path])
            return subprocess.CompletedProcess(cmd, 0 if pod in readable else 1, stdout="", stderr="")
        return run

    def test_lists_the_pods_without_the_file(self):
        with mock.patch.object(companies.subprocess, "run", side_effect=self.fake_run({"keycloak-a"})):
            self.assertEqual(companies.vault_check(None)("acme"), ["keycloak-b"])
        with mock.patch.object(companies.subprocess, "run", side_effect=self.fake_run({"keycloak-a", "keycloak-b"})):
            self.assertEqual(companies.vault_check(None)("acme"), [])

    def test_no_pods_listed_is_a_failure(self):
        with mock.patch.object(companies.subprocess, "run", side_effect=self.fake_run(set(), listed=False)):
            with self.assertRaisesRegex(companies.Failed, "cannot list"):
                companies.vault_check(None)("acme")


class KcadmTest(unittest.TestCase):
    def test_the_command_and_its_input(self):
        done = subprocess.CompletedProcess([], 0, stdout=b"{}", stderr=b"")
        with mock.patch.object(companies.subprocess, "run", return_value=done) as run:
            companies.kcadm("lab", "keycloak-abc")(["create", "x", "-f", "-"], {"a": 1})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:9], ["kubectl", "--context", "lab", "-n", "keycloak", "exec", "-i",
                                   "keycloak-abc", "-c"])
        self.assertEqual(cmd[-4:], ["-r", "mcp", "--config", "/tmp/kcadm.config"])
        self.assertEqual(run.call_args.kwargs["input"], b'{"a": 1}')

    def test_a_kcadm_error_is_a_failure_with_its_message(self):
        done = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"Session has expired. Login again")
        with mock.patch.object(companies.subprocess, "run", return_value=done):
            with self.assertRaisesRegex(companies.Failed, "Login again"):
                companies.kcadm(None, "p")(["get", "x"])

    def test_not_found_is_told_apart(self):
        done = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"Resource not found for url: http://x")
        with mock.patch.object(companies.subprocess, "run", return_value=done):
            with self.assertRaises(companies.NotFound):
                companies.kcadm(None, "p")(["get", "x"])

    def test_kubectl_missing_is_a_failure(self):
        with mock.patch.object(companies.subprocess, "run", side_effect=FileNotFoundError("kubectl")):
            with self.assertRaises(companies.Failed):
                companies.kcadm(None, "p")(["get", "x"])

    def test_main_refuses_the_reserved_name_in_one_line_before_any_call(self):
        def never(context, pod):
            def run(args, body=None):
                raise AssertionError(f"called kcadm.sh {args}")
            return run
        for argv in (["link", "--company", "unknown", "--issuer", ISSUER, "--client-id", "platform"],
                     ["enable", "--company", "unknown"]):
            with self.subTest(argv=argv[0]):
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(companies, "kcadm", never), mock.patch.object(companies, "vault_check", lambda c: None), \
                        contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                    code = companies.main(["--pod", "p"] + argv)
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(err.getvalue().count("\n"), 1, err.getvalue())
                self.assertIn("--company unknown: reserved", err.getvalue())

    def test_main_reports_a_failure_on_stderr_with_exit_one(self):
        def broken(context, pod):
            def run(args, body=None):
                raise companies.Failed("kcadm.sh get users/profile: Login again")
            return run
        err = io.StringIO()
        with mock.patch.object(companies, "kcadm", broken), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            code = companies.main(["--pod", "p", "prepare"])
        self.assertEqual(code, 1)
        self.assertIn("companies: kcadm.sh get users/profile: Login again", err.getvalue())


if __name__ == "__main__":
    unittest.main()
