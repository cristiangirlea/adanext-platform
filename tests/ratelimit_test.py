"""The shared rate-limit count: the ratelimit module as rendered, the gateway's policy that asks it,
the values that fill its limits, the collector's job that reads its health, and the gateway's two
replicas that make it needed."""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402
from gateway_limits_test import EXAMPLE, GATEWAY, kustomize, limits_policy  # noqa: E402
from platformctl import common, contract, values  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.path.join(ROOT, "modules", "ratelimit", "profiles", "local")
GATEWAY_PODS = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "agentgateway-system"}},
                "podSelector": {"matchLabels": {"gateway.networking.k8s.io/gateway-name": "agentgateway-proxy"}}}
COLLECTOR = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "telemetry"}},
             "podSelector": {"matchLabels": {"app": "otel-collector"}}}
PINNED = re.compile(r"^docker\.io/[a-z0-9/]+:[\w.-]+@sha256:[0-9a-f]{64}$")


class RateLimitModuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = kustomize(LOCAL)
        cls.docs = rendered.documents(cls.text)
        cls.example = common.load_toml(EXAMPLE)
        cls.gateway = rendered.documents(kustomize(GATEWAY))

    def deployment(self, name):
        return rendered.find(self.docs, "Deployment", name, "ratelimit")["spec"]["template"]

    def config(self, text=None):
        cm = rendered.find(rendered.documents(text or self.text), "ConfigMap", "ratelimit-config", "ratelimit")
        return rendered.parse(cm["data"]["config.yaml"])

    def test_the_service_limits_the_keys_the_gateway_sends_in_one_minute_windows(self):
        config = self.config()
        glob = limits_policy(self.gateway)["spec"]["traffic"]["rateLimit"]["global"]
        self.assertEqual(config["domain"], glob["domain"])
        sent = [e["name"] for d in glob["descriptors"] for e in d["entries"]]
        self.assertEqual([d["key"] for d in config["descriptors"]], sent)
        self.assertEqual([d["rate_limit"]["unit"] for d in config["descriptors"]], ["minute", "minute"])
        # Each descriptor carries one entry: the user, or the company, never the two together.
        self.assertEqual([[e["expression"] for e in d["entries"]] for d in glob["descriptors"]],
                         [["jwt.sub"], ["jwt.company"]])
        # No override in the policy: the limits live in the service's configuration alone.
        self.assertTrue(all(set(d) == {"entries"} for d in glob["descriptors"]))

    def test_the_settings_fill_each_window_with_a_minute_of_calls_and_a_burst(self):
        # The example: a user 5 a second and 50 more, a company 100 a second and 500 more.
        limits = self.example["limits"]
        self.assertEqual([limits[k] for k in ("user_requests_per_second", "user_burst", "company_requests_per_second",
                                              "company_burst")], [5, 50, 100, 500])
        config = self.config(values.substitute(self.text, self.example))
        per_minute = [d["rate_limit"]["requests_per_unit"] for d in config["descriptors"]]
        self.assertEqual(per_minute, [350, 6500])
        self.assertTrue(all(type(n) is int for n in per_minute))

    def test_a_new_limit_restarts_the_service(self):
        # The service reads its configuration at start here (no watch on the mounted folder's
        # swaps), so the limits are in the pod template too.
        annotations = self.deployment("ratelimit")["metadata"]["annotations"]
        self.assertEqual(annotations["platform.adanext/limits"],
                         "user ${PLATFORM_LIMITS_USER_PER_MINUTE}, company ${PLATFORM_LIMITS_COMPANY_PER_MINUTE}")

    def test_the_gateway_asks_the_service_and_lets_calls_through_when_it_does_not_answer(self):
        glob = limits_policy(self.gateway)["spec"]["traffic"]["rateLimit"]["global"]
        self.assertEqual(glob["failureMode"], "FailOpen")
        ref = glob["backendRef"]
        self.assertEqual(ref, {"name": "ratelimit", "namespace": "ratelimit", "kind": "Service", "port": 8081})
        svc = rendered.find(self.docs, "Service", "ratelimit", "ratelimit")["spec"]
        self.assertEqual(svc["ports"], [{"name": "grpc", "port": 8081, "targetPort": "grpc",
                                         "appProtocol": "kubernetes.io/h2c"}])
        ports = {p["name"]: p["containerPort"] for p in self.deployment("ratelimit")["spec"]["containers"][0]["ports"]}
        self.assertEqual(ports, {"grpc": 8081, "http": 8080, "metrics": 9090})
        grant = rendered.find(self.docs, "ReferenceGrant", "agentgateway-ratelimit", "ratelimit")["spec"]
        self.assertEqual(grant, {"from": [{"group": "agentgateway.dev", "kind": "AgentgatewayPolicy",
                                           "namespace": "agentgateway-system"}],
                                 "to": [{"group": "", "kind": "Service", "name": "ratelimit"}]})

    def test_a_service_that_cannot_reach_its_store_is_not_ready_but_not_restarted(self):
        c = self.deployment("ratelimit")["spec"]["containers"][0]
        env = {e["name"]: e["value"] for e in c["env"]}
        self.assertEqual(env["REDIS_HEALTH_CHECK_ACTIVE_CONNECTION"], "true")
        self.assertEqual(env["REDIS_URL"], "ratelimit-store.ratelimit.svc:6379")
        self.assertEqual((env["USE_PROMETHEUS"], env["PROMETHEUS_ADDR"], env["USE_STATSD"]), ("true", ":9090", "false"))
        self.assertEqual(c["readinessProbe"]["httpGet"], {"path": "/healthcheck", "port": "http"})
        self.assertEqual(c["livenessProbe"]["tcpSocket"], {"port": "grpc"})
        # The configuration sits where the service looks: RUNTIME_ROOT/RUNTIME_SUBDIRECTORY/config.
        self.assertEqual(c["volumeMounts"], [{"name": "config", "mountPath": "/data/ratelimit/config", "readOnly": True}])
        self.assertEqual((env["RUNTIME_ROOT"], env["RUNTIME_SUBDIRECTORY"]), ("/data", "ratelimit"))
        # A ConfigMap volume also holds each file in a hidden folder: read twice, the domain is
        # a duplicate and the service refuses every check.
        self.assertEqual(env["RUNTIME_IGNOREDOTFILES"], "true")

    def test_the_store_keeps_nothing_on_disk_and_is_bounded(self):
        c = self.deployment("ratelimit-store")["spec"]["containers"][0]
        self.assertEqual(c["args"], ["--save", "", "--appendonly", "no", "--maxmemory", "64mb",
                                     "--maxmemory-policy", "allkeys-lru"])
        self.assertEqual(self.deployment("ratelimit-store")["spec"]["volumes"],
                         [{"name": "data", "emptyDir": {"sizeLimit": "16Mi"}}])

    def test_there_is_never_a_second_store(self):
        # Two stores would each keep counts of their own; a rollout replaces the one store.
        spec = rendered.find(self.docs, "Deployment", "ratelimit-store", "ratelimit")["spec"]
        self.assertEqual((spec["replicas"], spec["strategy"]), (1, {"type": "Recreate"}))

    def test_both_run_pinned_non_root_read_only_and_bounded(self):
        for name in ("ratelimit", "ratelimit-store"):
            with self.subTest(name=name):
                pod = self.deployment(name)["spec"]
                self.assertIs(pod["automountServiceAccountToken"], False)
                self.assertIs(pod["securityContext"]["runAsNonRoot"], True)
                self.assertNotEqual(pod["securityContext"]["runAsUser"], 0)
                self.assertEqual(pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
                (c,) = pod["containers"]
                self.assertRegex(c["image"], PINNED)
                self.assertEqual(c["securityContext"], {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                        "capabilities": {"drop": ["ALL"]}})
                self.assertIn("memory", c["resources"]["limits"])
                self.assertEqual(set(c["resources"]["requests"]), {"cpu", "memory"})

    def test_only_the_gateway_asks_and_only_the_collector_reads_metrics(self):
        policy = rendered.find(self.docs, "NetworkPolicy", "ratelimit", "ratelimit")["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": {"app": "ratelimit"}})
        self.assertEqual(policy["policyTypes"], ["Ingress", "Egress"])
        self.assertEqual(policy["ingress"], [
            {"from": [GATEWAY_PODS], "ports": [{"protocol": "TCP", "port": 8081}]},
            {"from": [COLLECTOR], "ports": [{"protocol": "TCP", "port": 9090}]}])
        # It reaches the cluster's DNS and its store, and nothing else.
        self.assertEqual(policy["egress"], [
            {"to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                     "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
             "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]},
            {"to": [{"podSelector": {"matchLabels": {"app": "ratelimit-store"}}}],
             "ports": [{"protocol": "TCP", "port": 6379}]}])
        # The selector is the gateway module's own for its pods.
        gateway_policy = rendered.find(self.gateway, "NetworkPolicy", "agentgateway-proxy", "agentgateway-system")
        self.assertEqual(gateway_policy["spec"]["podSelector"], GATEWAY_PODS["podSelector"])

    def test_only_the_service_reaches_the_store(self):
        policy = rendered.find(self.docs, "NetworkPolicy", "ratelimit-store", "ratelimit")["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": {"app": "ratelimit-store"}})
        self.assertEqual(policy["ingress"], [{"from": [{"podSelector": {"matchLabels": {"app": "ratelimit"}}}],
                                              "ports": [{"protocol": "TCP", "port": 6379}]}])
        # The store reaches nothing.
        self.assertEqual(policy["policyTypes"], ["Ingress", "Egress"])
        self.assertEqual(policy["egress"], [])
        svc = rendered.find(self.docs, "Service", "ratelimit-store", "ratelimit")["spec"]
        self.assertEqual(svc, {"selector": {"app": "ratelimit-store"},
                               "ports": [{"name": "valkey", "port": 6379, "targetPort": "valkey"}]})

    def test_the_collector_scrapes_every_ready_replica(self):
        svc = rendered.find(self.docs, "Service", "ratelimit-metrics", "ratelimit")["spec"]
        self.assertEqual(svc, {"clusterIP": "None", "selector": {"app": "ratelimit"},
                               "ports": [{"name": "metrics", "port": 9090, "targetPort": "metrics"}]})
        with open(os.path.join(ROOT, "modules", "telemetry", "base", "collector.json"), encoding="utf-8") as f:
            jobs = {j["job_name"]: j for j in json.load(f)["receivers"]["prometheus/health"]["config"]["scrape_configs"]}
        self.assertEqual(jobs["ratelimit"]["dns_sd_configs"], [
            {"names": ["ratelimit-metrics.ratelimit.svc"], "type": "A", "port": 9090, "refresh_interval": "30s"}])

    def test_the_gateway_needs_the_module(self):
        modules = os.path.join(ROOT, "modules")
        self.assertIn("ratelimit", contract.load(modules, "gateway")["needs"])
        self.assertEqual(contract.load(modules, "ratelimit")["values"],
                         ["PLATFORM_LIMITS_USER_PER_MINUTE", "PLATFORM_LIMITS_COMPANY_PER_MINUTE"])


class GatewayReplicasTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.params = rendered.find(rendered.documents(kustomize(GATEWAY)), "AgentgatewayParameters",
                                   "agentgateway-proxy", "agentgateway-system")["spec"]

    def test_two_replicas_spread_over_nodes(self):
        deployment = self.params["deployment"]["spec"]
        self.assertEqual(deployment["replicas"], 2)
        (spread,) = deployment["template"]["spec"]["topologySpreadConstraints"]
        # A hard rule, so two nodes always get one each; a cordoned or tainted node does not count,
        # so a drain or a single node still schedules both.
        self.assertEqual(spread, {"maxSkew": 1, "topologyKey": "kubernetes.io/hostname",
                                  "whenUnsatisfiable": "DoNotSchedule", "nodeTaintsPolicy": "Honor",
                                  # Spread within each rollout: old and new pods counted together could
                                  # leave both new ones on one node.
                                  "matchLabelKeys": ["pod-template-hash"],
                                  "labelSelector": {"matchLabels": GATEWAY_PODS["podSelector"]["matchLabels"]}})

    def test_a_drain_takes_one_replica_at_a_time(self):
        self.assertEqual(self.params["podDisruptionBudget"], {"spec": {"maxUnavailable": 1}})

    def test_the_service_stays_inside_the_cluster(self):
        self.assertEqual(self.params["service"], {"spec": {"type": "ClusterIP"}})


if __name__ == "__main__":
    unittest.main()
