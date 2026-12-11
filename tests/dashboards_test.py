"""The dashboards module, rendered (docs/decisions/0014): Grafana is pinned and locked down and
reads its secrets as files; it signs users in only through the identity module's `mcp` realm, with
PKCE, a checked ID token and a role from the client, and has no other way in; its data sources are
the stores' own Services, each of which admits it on that port only; and its dashboards are all
provisioned, read-only, with every query naming only series the metrics store receives."""
import configparser
import glob
import json
import os
import re
import sys
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402
from alerts_test import allowed, names  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULES = os.path.join(ROOT, "modules")
DASHBOARDS = os.path.join(MODULES, "dashboards", "base", "dashboards")
GRAFANA = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "dashboards"}},
           "podSelector": {"matchLabels": {"app": "grafana"}}}
KEYCLOAK = "http://keycloak.keycloak.svc:8080/realms/mcp/protocol/openid-connect/"
AUTH = "https://auth.${PLATFORM_DOMAIN}/realms/mcp/protocol/openid-connect/"


def local(module):
    return rendered.render(os.path.join(MODULES, module, "profiles", "local"))


def ini(text):
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    parser.read_string(text)
    return parser


def peers_on(policy, port):
    """The peers a NetworkPolicy admits on `port`."""
    found = []
    for rule in policy["spec"]["ingress"]:
        if any(p.get("port") == port for p in rule.get("ports", [])):
            found += rule.get("from", [])
    return found


def ports_of(policy, peer):
    """Every port a NetworkPolicy admits `peer` on."""
    found = set()
    for rule in policy["spec"]["ingress"]:
        if peer in rule.get("from", []):
            found |= {p.get("port") for p in rule.get("ports", [])}
    return found


class Render(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = local("dashboards")
        cls.stores = {m: local(m) for m in ("metrics", "logs", "traces", "identity")}
        cls.config = rendered.find(cls.docs, "ConfigMap", "grafana-config", "dashboards")["data"]
        cls.ini = ini(cls.config["grafana.ini"])
        cls.sts = rendered.find(cls.docs, "StatefulSet", "grafana", "dashboards")
        cls.pod = cls.sts["spec"]["template"]["spec"]


class PodTest(Render):
    def test_the_image_is_pinned_by_tag_and_digest(self):
        image = self.pod["containers"][0]["image"]
        self.assertRegex(image, r"^grafana/grafana:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$")

    def test_the_pod_is_locked_down(self):
        self.assertIs(self.pod["automountServiceAccountToken"], False)
        sc = self.pod["securityContext"]
        self.assertIs(sc["runAsNonRoot"], True)
        self.assertEqual(sc["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertEqual(len(self.pod["containers"]), 1)
        self.assertNotIn("initContainers", self.pod)
        c = self.pod["containers"][0]
        self.assertEqual(c["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                "capabilities": {"drop": ["ALL"]}})
        self.assertIn("memory", c["resources"]["limits"])
        self.assertTrue(c["resources"]["requests"])
        self.assertEqual(self.sts["spec"]["replicas"], 1)

    def test_secrets_are_files_never_the_environment(self):
        c = self.pod["containers"][0]
        for e in c.get("env", []):
            self.assertNotIn("valueFrom", e, e)
        self.assertNotIn("envFrom", c)
        secrets = [v for v in self.pod["volumes"] if "secret" in v]
        self.assertEqual(len(secrets), 1)
        self.assertEqual(secrets[0]["secret"]["secretName"], "grafana")
        self.assertNotIn("optional", secrets[0]["secret"])
        mount = [m for m in c["volumeMounts"] if m["name"] == secrets[0]["name"]][0]
        self.assertIs(mount["readOnly"], True)
        paths = {i["key"]: f"{mount['mountPath']}/{i['path']}" for i in secrets[0]["secret"]["items"]}
        self.assertEqual(self.ini["security"]["secret_key"], f"$__file{{{paths['secret-key']}}}")
        self.assertEqual(self.ini["auth.generic_oauth"]["client_secret"], f"$__file{{{paths['client-secret']}}}")
        self.assertEqual(self.ini["security"]["admin_password"], f"$__file{{{paths['admin-password']}}}")

    def test_it_reads_the_rendered_config_and_provisioning(self):
        c = self.pod["containers"][0]
        env = {e["name"]: e["value"] for e in c["env"]}
        mounts = {m["name"]: m for m in c["volumeMounts"]}
        volumes = {v["name"]: v for v in self.pod["volumes"]}
        config = [n for n, v in volumes.items() if v.get("configMap", {}).get("items", [{}])[0].get("key") == "grafana.ini"]
        self.assertEqual(len(config), 1)
        self.assertEqual(env["GF_PATHS_CONFIG"], mounts[config[0]]["mountPath"] + "/grafana.ini")
        prov = volumes["provisioning"]["configMap"]
        self.assertEqual({i["key"]: i["path"] for i in prov["items"]},
                         {"datasources.yaml": "datasources/platform.yaml", "dashboards.yaml": "dashboards/platform.yaml"})
        self.assertEqual(env["GF_PATHS_PROVISIONING"], mounts["provisioning"]["mountPath"])
        provider = rendered.parse(self.config["dashboards.yaml"])["providers"]
        self.assertEqual(len(provider), 1)
        # Each module's dashboards in a folder of their own, below the one path Grafana reads.
        self.assertEqual(mounts["dashboards"]["mountPath"], provider[0]["options"]["path"] + "/platform")
        # The files are the only source: no browser saves, and a removed file removes its dashboard.
        self.assertIs(provider[0]["allowUiUpdates"], False)
        self.assertIs(provider[0]["disableDeletion"], False)
        cm = rendered.find(self.docs, "ConfigMap", "dashboards-platform", "dashboards")
        self.assertEqual(volumes["dashboards"]["configMap"], {"name": cm["metadata"]["name"]})
        under = [m["mountPath"] for m in mounts.values() if m["mountPath"].startswith(provider[0]["options"]["path"] + "/")]
        self.assertEqual(len(under), len(set(under)))
        for m in mounts.values():
            if m["name"] not in ("data", "tmp"):
                self.assertIs(m.get("readOnly"), True, m)


class SignInTest(Render):
    def test_no_way_in_but_the_identity_module(self):
        i = self.ini
        # The local administrator keeps the organization's role sync working; no one signs in as it.
        self.assertNotIn("disable_initial_admin_creation", i["security"])
        self.assertEqual(i["security"]["admin_user"], "local-admin")
        self.assertTrue(i["security"]["admin_email"].endswith(".invalid"))
        self.assertEqual(i["auth"]["disable_login_form"], "true")
        self.assertEqual(i["auth.basic"]["enabled"], "false")
        self.assertEqual(i["auth.anonymous"]["enabled"], "false")
        self.assertEqual(i["users"]["allow_sign_up"], "false")
        self.assertEqual(i["auth.generic_oauth"]["enabled"], "true")
        # No other sign-in section is switched on.
        for section in i.sections():
            if section.startswith("auth.") and section not in ("auth.generic_oauth", "auth.basic", "auth.anonymous"):
                self.fail(f"[{section}] is set")

    def test_it_signs_in_through_the_mcp_realm_with_pkce_and_a_checked_id_token(self):
        o = self.ini["auth.generic_oauth"]
        self.assertEqual(o["client_id"], "grafana")
        self.assertEqual(o["auth_url"], AUTH + "auth")
        self.assertEqual(o["token_url"], KEYCLOAK + "token")
        self.assertEqual(o["api_url"], KEYCLOAK + "userinfo")
        self.assertEqual(o["jwk_set_url"], KEYCLOAK + "certs")
        self.assertEqual(o["use_pkce"], "true")
        self.assertEqual(o["validate_id_token"], "true")
        self.assertEqual(o["scopes"], "openid")
        self.assertNotIn("tls_skip_verify_insecure", o)
        logout = urllib.parse.urlsplit(o["signout_redirect_url"])
        self.assertEqual(f"{logout.scheme}://{logout.netloc}{logout.path}", AUTH + "logout")
        q = urllib.parse.parse_qs(logout.query)
        self.assertEqual(q["client_id"], ["grafana"])
        self.assertEqual(q["post_logout_redirect_uri"], ["https://grafana.${PLATFORM_DOMAIN}/login"])
        self.assertEqual(self.ini["server"]["root_url"], "https://grafana.${PLATFORM_DOMAIN}/")

    def test_a_user_without_a_role_from_the_client_is_refused(self):
        o = self.ini["auth.generic_oauth"]
        self.assertEqual(o["role_attribute_strict"], "true")
        self.assertEqual(o["allow_assign_grafana_admin"], "false")
        self.assertEqual(o["skip_org_role_sync"], "false")
        self.assertNotIn("org_mapping", o)
        self.assertNotIn("groups_attribute_path", o)
        self.assertNotIn("allowed_domains", o)
        # Each Grafana role comes from one client role; nothing maps to Admin, and a user with a
        # company (a company's user) gets none.
        path = o["role_attribute_path"]
        self.assertTrue(path.startswith("!company && ("), path)
        self.assertEqual(re.findall(r"contains\(grafana_roles\[\*\], '(\w+)'\) && '(\w+)'", path),
                         [("editor", "Editor"), ("viewer", "Viewer")])
        self.assertEqual(path.count("||"), 1)
        self.assertNotIn("Admin", path)
        self.assertNotRegex(path, r"\|\| *'")

    def test_the_client_tool_issues_the_claims_grafana_reads(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("client", os.path.join(MODULES, "dashboards", "admin", "client.py"))
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        o = self.ini["auth.generic_oauth"]
        claims = {m["config"].get("claim.name") for m in client.MAPPERS} | {"name"}
        for key in ("login_attribute_path", "name_attribute_path", "email_attribute_path"):
            self.assertIn(o[key], claims)
        self.assertIn("grafana_roles", claims)
        self.assertEqual(client.wanted("example.invalid")["redirectUris"], ["https://grafana.example.invalid/login/generic_oauth"])
        self.assertEqual(set(client.ROLES), {"viewer", "editor"})
        self.assertIn("company", claims)

    def test_cookies_and_headers_are_strict_and_nothing_leaves_the_platform(self):
        s = self.ini["security"]
        for key in ("cookie_secure", "strict_transport_security", "content_security_policy", "disable_gravatar"):
            self.assertEqual(s[key], "true", key)
        self.assertNotIn("allow_embedding", s)
        self.assertEqual(s["x_xss_protection"], "false")
        self.assertEqual(s["cookie_samesite"], "lax")
        a = self.ini["analytics"]
        for key in ("reporting_enabled", "check_for_updates", "check_for_plugin_updates", "feedback_links_enabled"):
            self.assertEqual(a[key], "false", key)
        self.assertEqual(self.ini["news"]["news_feed_enabled"], "false")
        self.assertEqual(self.ini["plugins"]["preinstall_disabled"], "true")
        self.assertEqual(self.ini["plugins"]["public_key_retrieval_disabled"], "true")
        self.assertEqual(self.ini["snapshots"]["enabled"], "false")
        self.assertEqual(self.ini["snapshots"]["external_enabled"], "false")
        self.assertEqual(self.ini["public_dashboards"]["enabled"], "false")
        self.assertEqual(self.ini["unified_alerting"]["enabled"], "false")

    def test_it_is_served_at_its_own_host_with_its_certificate(self):
        ingress = rendered.find(self.docs, "Ingress", "grafana", "dashboards")
        self.assertEqual(ingress["spec"]["tls"], [{"hosts": ["grafana.${PLATFORM_DOMAIN}"], "secretName": "grafana-tls"}])
        backend = ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
        self.assertEqual(backend, {"name": "grafana", "port": {"number": 3000}})
        cert = rendered.find(self.docs, "Certificate", "grafana-tls", "dashboards")
        self.assertEqual(cert["spec"]["dnsNames"], ["grafana.${PLATFORM_DOMAIN}"])
        self.assertEqual(cert["spec"]["issuerRef"]["name"], "platform")


class PolicyTest(Render):
    def test_only_the_ingress_controller_reaches_grafana(self):
        policy = rendered.find(self.docs, "NetworkPolicy", "grafana", "dashboards")
        self.assertEqual(policy["spec"]["podSelector"], {"matchLabels": {"app": "grafana"}})
        self.assertEqual(policy["spec"]["ingress"], [{
            "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                      "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}}}],
            "ports": [{"port": 3000}]}])

    def test_each_data_source_is_a_stores_service_that_admits_grafana_there_only(self):
        sources = rendered.parse(self.config["datasources.yaml"])
        self.assertIs(sources["prune"], True)
        stores = {"prometheus": ("metrics", "prometheus"), "loki": ("logs", "loki"), "tempo": ("traces", "tempo")}
        self.assertEqual(sorted(s["type"] for s in sources["datasources"]), sorted(stores))
        for s in sources["datasources"]:
            module, name = stores[s["type"]]
            url = urllib.parse.urlsplit(s["url"])
            self.assertEqual(url.scheme, "http")
            host, namespace, svc = url.hostname.split(".")
            self.assertEqual((host, svc), (name, "svc"))
            service = rendered.find(self.stores[module], "Service", name, namespace)
            self.assertIn(url.port, [p["port"] for p in service["spec"]["ports"]])
            if module == "logs":
                # The log store's read-only query port, never Loki's own (tests/logs_query_test.py).
                self.assertEqual([p["name"] for p in service["spec"]["ports"] if p["port"] == url.port], ["query"])
            self.assertIs(s["editable"], False)
            self.assertEqual(s["access"], "proxy")
            self.assertNotIn("basicAuth", s)
            policy = rendered.find(self.stores[module], "NetworkPolicy", name, namespace)
            self.assertEqual(ports_of(policy, GRAFANA), {url.port}, module)
        self.assertEqual(len({s["uid"] for s in sources["datasources"]}), 3)

    def test_keycloak_admits_grafana_on_its_http_port_only(self):
        policy = rendered.find(self.stores["identity"], "NetworkPolicy", "keycloak", "keycloak")
        self.assertEqual(ports_of(policy, GRAFANA), {8080})
        self.assertIn(GRAFANA, peers_on(policy, 8080))
        self.assertTrue(self.ini["auth.generic_oauth"]["token_url"].startswith("http://keycloak.keycloak.svc:8080/"))


def dashboards():
    """Each dashboard as Grafana reads it: the rendered ConfigMap's entries."""
    cm = rendered.find(rendered.render(os.path.join(MODULES, "dashboards", "profiles", "local")),
                       "ConfigMap", "dashboards-platform", "dashboards")
    for name in sorted(cm["data"]):
        yield name, json.loads(cm["data"][name])


def panels(dash):
    for p in dash["panels"]:
        yield p
        yield from p.get("panels", [])


class DashboardsTest(Render):
    def test_the_up_panel_shows_every_job_the_collector_scrapes(self):
        health = dict(dashboards())["health.json"]
        (up,) = [p for p in panels(health) if p.get("title") == "Up"]
        match = re.fullmatch(r'up\{job=~"([a-z|-]+)"\}', up["targets"][0]["expr"])
        self.assertIsNotNone(match, up["targets"][0]["expr"])
        with open(os.path.join(MODULES, "telemetry", "base", "collector.json"), encoding="utf-8") as f:
            c = json.load(f)
        jobs = [j["job_name"] for r in c["receivers"].values() for j in r.get("config", {}).get("scrape_configs", [])]
        self.assertGreaterEqual(len(jobs), 9)
        self.assertEqual(sorted(match.group(1).split("|")), sorted(jobs))

    def test_every_file_is_provisioned_and_every_provisioned_file_exists(self):
        cm = rendered.find(self.docs, "ConfigMap", "dashboards-platform", "dashboards")
        files = sorted(os.path.basename(p) for p in glob.glob(os.path.join(DASHBOARDS, "*.json")))
        self.assertEqual(sorted(cm["data"]), files)

    def test_each_dashboard_has_a_stable_uid_and_cannot_be_saved_from_the_browser(self):
        uids = [d["uid"] for _, d in dashboards()]
        self.assertEqual(sorted(uids), ["platform-gateway", "platform-health"])
        for name, d in dashboards():
            self.assertIs(d["editable"], False, name)
            self.assertNotIn("id", d, name)
            self.assertEqual(len({p["id"] for p in panels(d)}), len(list(panels(d))), name)

    def test_every_query_uses_the_metrics_data_source_and_names_only_series_the_store_receives(self):
        uids = {s["uid"] for s in rendered.parse(self.config["datasources.yaml"])["datasources"]}
        count = 0
        for name, d in dashboards():
            queries = [(t["expr"], t["datasource"]) for p in panels(d) for t in p.get("targets", [])]
            for v in d["templating"]["list"]:
                self.assertEqual(v["type"], "query", (name, v["name"]))
                # What Grafana runs is query.query; the definition is only its label, and must match.
                self.assertEqual(v["definition"], v["query"]["query"], (name, v["name"]))
                queries.append((v["query"]["query"], v["datasource"]))
            for p in panels(d):
                if p["type"] != "row":
                    self.assertTrue(p.get("targets"), (name, p["title"]))
            for expr, source in queries:
                count += 1
                self.assertEqual(source, {"type": "prometheus", "uid": "metrics"}, (name, expr))
                self.assertIn(source["uid"], uids)
                variable = re.fullmatch(r"label_values\((\w+), *\w+\)", expr)
                selected = [("name", variable.group(1))] if variable else names(expr)
                # A metric-name regex could select anything: dashboards name their series.
                self.assertFalse([n for kind, n in selected if kind != "name"], (name, expr))
                found = [n for _, n in selected]
                self.assertTrue(found, (name, expr))
                for n in found:
                    self.assertTrue(allowed(n), (name, n, expr))
        self.assertGreater(count, 30)

    def test_no_dashboard_writes_a_placeholder(self):
        for name, _ in dashboards():
            with open(os.path.join(DASHBOARDS, name), encoding="utf-8") as f:
                self.assertNotIn("${", f.read(), name)

    def test_the_checker_refuses_a_series_the_store_does_not_receive(self):
        self.assertFalse(allowed("agentgateway_mcp_requests_total"))
        self.assertTrue(allowed("agentgateway_request_duration_seconds_bucket"))


if __name__ == "__main__":
    unittest.main()
