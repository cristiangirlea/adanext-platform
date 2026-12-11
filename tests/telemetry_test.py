"""The telemetry and metrics modules: every metrics pipeline passes the label guard, which lets
company through and never a label that names a user; the gateway adds only company; the store
takes writes only from the collector; and the collector reads only the gateway's pods."""
import json
import os
import re
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TELEMETRY = os.path.join(ROOT, "modules", "telemetry")
METRICS = os.path.join(ROOT, "modules", "metrics")
GUARD = "transform/labels"
# Every label the gateway's metrics carry at the pinned version (its label sets, and a live scrape).
GATEWAY_LABELS = ["action", "ate_router_outcome", "ate_router_resume", "backend", "bind", "error_type",
                  "gateway", "gen_ai_operation_name", "gen_ai_request_model", "gen_ai_response_model",
                  "gen_ai_system", "gen_ai_token_type", "kind", "listener", "method", "outcome", "phase",
                  "protocol", "reason", "resource", "resource_type", "route", "route_rule", "server",
                  "status", "subtype", "tag", "transport"]
USER_LABELS = ["user", "user_id", "sub", "email", "username", "preferred_username", "name",
               "session_id", "client_id", "azp", "ip", "client_address", "groups"]


def collector():
    with open(os.path.join(TELEMETRY, "base", "collector.json"), encoding="utf-8") as f:
        return json.load(f)


def allowed():
    """The guard's pattern, as Python reads it (a plain anchored alternation reads the same in RE2)."""
    statements = collector()["processors"][GUARD]["metric_statements"]
    found = [re.fullmatch(r'keep_matching_keys\(datapoint\.attributes, "(.*)"\)', s)
             for group in statements if group["context"] == "datapoint" for s in group["statements"]]
    found = [m.group(1) for m in found if m]
    if len(found) != 1:
        raise AssertionError(f"expected one keep_matching_keys on datapoint attributes, found {len(found)}")
    return re.compile(found[0])


class CollectorTest(unittest.TestCase):
    def test_every_metrics_pipeline_is_limited_then_guarded_then_batched(self):
        pipelines = {n: p for n, p in collector()["service"]["pipelines"].items()
                     if n == "metrics" or n.startswith("metrics/")}
        self.assertTrue(pipelines)
        for name, p in pipelines.items():
            self.assertEqual(p["processors"], ["memory_limiter", GUARD, "batch"], name)

    def test_the_guard_is_exactly_these_statements(self):
        # The whole processor, so no condition, extra statement or later re-add can weaken it.
        guard = collector()["processors"][GUARD]
        datapoint = guard["metric_statements"][2]["statements"]
        self.assertEqual(guard, {"error_mode": "propagate", "metric_statements": [
            {"context": "resource", "statements": [
                'keep_matching_keys(resource.attributes, "^(service\\\\.name|service\\\\.instance\\\\.id|'
                'server\\\\.address|server\\\\.port|url\\\\.scheme)$")']},
            {"context": "scope", "statements": [
                'keep_matching_keys(scope.attributes, "^$")', 'set(scope.name, "gateway")',
                'set(scope.version, "")']},
            {"context": "datapoint", "statements": [
                datapoint[0], "set(datapoint.exemplars, nil)"]}]})
        # And the allow-list itself is exactly company and the gateway's labels.
        self.assertEqual(set(allowed().pattern[2:-2].split("|")), {"company", *GATEWAY_LABELS})

    def test_resource_attributes_are_only_the_scrape_targets(self):
        statement = collector()["processors"][GUARD]["metric_statements"][0]["statements"][0]
        # The OTTL string literal unescaped once gives the pattern the collector runs.
        pattern = re.compile(re.fullmatch(r'keep_matching_keys\(resource\.attributes, "(.*)"\)', statement)
                             .group(1).replace("\\\\", "\\"))
        for key in ("service.name", "service.instance.id", "server.address", "server.port", "url.scheme"):
            self.assertTrue(pattern.fullmatch(key), key)
        for key in ("email", "user", "service_name", "servicexname", "k8s.pod.name"):
            self.assertIsNone(pattern.fullmatch(key), key)

    def test_the_guard_fails_closed(self):
        # propagate drops the data when a statement fails, instead of sending it unguarded.
        self.assertEqual(collector()["processors"][GUARD]["error_mode"], "propagate")

    def test_the_guard_keeps_company_and_the_gateway_labels(self):
        guard = allowed()
        for label in ["company"] + GATEWAY_LABELS:
            self.assertTrue(guard.fullmatch(label), label)

    def test_the_guard_drops_every_label_that_names_a_user(self):
        guard = allowed()
        for label in USER_LABELS:
            self.assertIsNone(guard.fullmatch(label), label)
        # Anchored: a name that only contains an allowed one is dropped too.
        for label in ("company_user", "user_company", "status_email", "xstatus"):
            self.assertIsNone(guard.search(label), label)

    def test_the_guard_pattern_is_one_anchored_list_of_names(self):
        pattern = allowed().pattern
        self.assertRegex(pattern, r"^\^\([a-z_|]+\)\$$")
        names = pattern[2:-2].split("|")
        self.assertEqual(len(names), len(set(names)))

    def test_it_scrapes_only_the_gateways_metrics_port(self):
        jobs = collector()["receivers"]["prometheus"]["config"]["scrape_configs"]
        self.assertEqual([j["job_name"] for j in jobs], ["gateway"])
        sd = jobs[0]["kubernetes_sd_configs"]
        self.assertEqual([s["namespaces"]["names"] for s in sd], [["agentgateway-system"]])
        self.assertEqual(jobs[0]["relabel_configs"],
                         [{"source_labels": ["__meta_kubernetes_pod_container_port_name"],
                           "regex": "metrics", "action": "keep"}])

    def test_one_scrape_is_bounded_and_never_redirected(self):
        job = collector()["receivers"]["prometheus"]["config"]["scrape_configs"][0]
        self.assertIs(job["follow_redirects"], False)
        self.assertEqual((job["body_size_limit"], job["sample_limit"], job["label_limit"]), ("10MB", 50000, 32))
        # A long value (a tool's name) would fail the whole scrape; the body limit bounds it instead.
        self.assertNotIn("label_value_length_limit", job)
        self.assertEqual(job["metric_relabel_configs"],
                         [{"source_labels": ["__name__"], "regex": "agentgateway_.+", "action": "keep"}])
        batch = collector()["processors"]["batch"]
        self.assertLessEqual(batch["send_batch_size"], batch["send_batch_max_size"])

    def test_metrics_go_only_to_the_metrics_store(self):
        c = collector()
        self.assertEqual(c["service"]["pipelines"]["metrics"]["exporters"], ["otlp_http/metrics"])
        self.assertEqual(c["exporters"], {"otlp_http/metrics": {
            "metrics_endpoint": "http://prometheus.metrics.svc:9090/api/v1/otlp/v1/metrics"}})


class GatewayLabelTest(unittest.TestCase):
    def test_the_gateway_adds_only_the_company(self):
        with open(os.path.join(TELEMETRY, "base", "gateway-metrics.yaml"), encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(re.findall(r"- name: (\S+)\n\s+expression: (.+)", text), [("company", "jwt.company")])


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        out = {}
        for name, module in (("telemetry", TELEMETRY), ("metrics", METRICS),
                             ("gateway", os.path.join(ROOT, "modules", "gateway"))):
            r = subprocess.run(["kubectl", "kustomize", os.path.join(module, "profiles", "local")],
                               capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                raise AssertionError(f"kubectl kustomize {name}: {r.stderr}")
            out[name] = r.stdout.split("\n---\n")
        cls.docs = out

    def one(self, module, kind, name):
        found = [d for d in self.docs[module] if re.search(rf"^kind: {kind}$", d, re.M)
                 and re.search(rf"^  name: {re.escape(name)}(-[a-z0-9]{{10}})?$", d, re.M)]
        self.assertEqual(len(found), 1, (module, kind, name))
        return found[0]

    def test_the_collector_runs_the_file_the_tests_read(self):
        doc = self.one("telemetry", "ConfigMap", "otel-collector-config")
        self.assertIn("collector.yaml: |", doc)
        self.assertIn('"' + GUARD + '"', doc)
        hashed = re.search(r"^  name: (otel-collector-config-[a-z0-9]{10})$", doc, re.M).group(1)
        self.assertIn(f"name: {hashed}", self.one("telemetry", "Deployment", "otel-collector"))

    def test_the_collector_may_only_read_pods_in_the_gateways_namespace(self):
        roles = [d for d in self.docs["telemetry"] if re.search(r"^kind: (Cluster)?Role(Binding)?$", d, re.M)]
        self.assertFalse([d for d in roles if "kind: Cluster" in d])
        role = self.one("telemetry", "Role", "telemetry-read-pods")
        self.assertIn("namespace: agentgateway-system", role)
        self.assertEqual(re.findall(r"resources:\n\s+- (\S+)", role), ["pods"])
        self.assertEqual(re.findall(r"- (get|list|watch|create|update|patch|delete)\b", role), ["get", "list", "watch"])

    def test_no_pod_reaches_the_collector(self):
        doc = self.one("telemetry", "NetworkPolicy", "otel-collector")
        self.assertRegex(doc, r"ingress: \[\]\n")

    def test_only_the_collector_reads_the_gateways_metrics(self):
        doc = self.one("gateway", "NetworkPolicy", "agentgateway-proxy")
        rules = doc[doc.index("\n  ingress:"):doc.index("\n  podSelector:")]
        open_rule, metrics_rule = rules.split("\n  - ")[1:]
        self.assertNotIn("from:", open_rule)
        self.assertEqual(sorted(re.findall(r"port: (\d+)", open_rule)), ["15021", "80"])
        self.assertRegex(metrics_rule, r"kubernetes.io/metadata.name: telemetry\n\s+podSelector:\n\s+matchLabels:\n\s+app: otel-collector")
        self.assertEqual(re.findall(r"port: (\d+)", metrics_rule), ["15020"])

    def test_only_the_collector_reaches_the_store(self):
        doc = self.one("metrics", "NetworkPolicy", "prometheus")
        self.assertEqual(doc.count("podSelector:"), 2)  # the store, and its one caller
        self.assertRegex(doc, r"kubernetes.io/metadata.name: telemetry\n\s+podSelector:\n\s+matchLabels:\n\s+app: otel-collector")
        self.assertNotIn("ipBlock", doc)

    def test_nothing_is_exposed_outside_the_cluster(self):
        for module in ("telemetry", "metrics"):
            docs = self.docs[module]
            self.assertFalse([d for d in docs if re.search(r"^kind: (Ingress|HTTPRoute)$", d, re.M)], module)
            self.assertFalse([d for d in docs if re.search(r"type: (LoadBalancer|NodePort)", d)], module)

    def test_the_store_keeps_a_bounded_amount(self):
        doc = self.one("metrics", "StatefulSet", "prometheus")
        self.assertIn("--storage.tsdb.retention.time=15d", doc)
        self.assertIn("--storage.tsdb.retention.size=8GB", doc)
        self.assertIn("storage: 10Gi", doc)

    def test_every_container_runs_pinned_and_without_privileges(self):
        for module in ("telemetry", "metrics"):
            for d in self.docs[module]:
                for image in re.findall(r"image: (\S+)", d):
                    self.assertRegex(image, r":[\w.-]+@sha256:[0-9a-f]{64}$", module)
                if re.search(r"^kind: (Deployment|StatefulSet)$", d, re.M):
                    self.assertIn("runAsNonRoot: true", d)
                    self.assertIn("readOnlyRootFilesystem: true", d)
                    self.assertIn("allowPrivilegeEscalation: false", d)


if __name__ == "__main__":
    unittest.main()
