"""What the platform's internal services may reach: each workload's egress policy as rendered, the
destinations it names, the destinations' own ingress policies, which must admit the caller, and the
addresses the workloads' configurations use, which must lead to an allowed port."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULES = os.path.join(ROOT, "modules")
# The modules whose workloads have an egress policy.
LIMITED = ["metrics", "logs", "traces", "dashboards", "ratelimit"]
DNS = ("kube-system", "DNS", "kube-dns")
DNS_PEER = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}
POD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob", "Pod"}

PROMETHEUS = ("metrics", "StatefulSet", "prometheus")
LOKI = ("logs", "StatefulSet", "loki")
TEMPO = ("traces", "StatefulSet", "tempo")
GRAFANA = ("dashboards", "StatefulSet", "grafana")
RATELIMIT = ("ratelimit", "Deployment", "ratelimit")
STORE = ("ratelimit", "Deployment", "ratelimit-store")

# What each workload reaches: (namespace, kind, name) -> {(namespace, kind, name, protocol, port)}.
EXPECTED = {
    PROMETHEUS: {DNS + ("UDP", 53), DNS + ("TCP", 53), ("alerts", "StatefulSet", "alertmanager", "TCP", 9093)},
    LOKI: set(),
    TEMPO: set(),
    GRAFANA: {DNS + ("UDP", 53), DNS + ("TCP", 53), ("keycloak", "Deployment", "keycloak", "TCP", 8080),
              PROMETHEUS + ("TCP", 9090), LOKI + ("TCP", 3102), TEMPO + ("TCP", 3200)},
    RATELIMIT: {DNS + ("UDP", 53), DNS + ("TCP", 53), STORE + ("TCP", 6379)},
    STORE: set(),
}

# The addresses each workload's configuration uses: (file, text it holds, Service namespace, name, port).
ADDRESSES = {
    PROMETHEUS: [
        ("metrics/base/prometheus.yml", "names: [alertmanager.alerts.svc]\n          type: A\n          port: 9093",
         "alerts", "alertmanager", 9093)],
    GRAFANA: [
        ("dashboards/base/grafana.ini", "token_url = http://keycloak.keycloak.svc:8080/", "keycloak", "keycloak", 8080),
        ("dashboards/base/grafana.ini", "api_url = http://keycloak.keycloak.svc:8080/", "keycloak", "keycloak", 8080),
        ("dashboards/base/grafana.ini", "jwk_set_url = http://keycloak.keycloak.svc:8080/", "keycloak", "keycloak", 8080),
        ("dashboards/base/datasources.yaml", "url: http://prometheus.metrics.svc:9090", "metrics", "prometheus", 9090),
        ("dashboards/base/datasources.yaml", "url: http://loki.logs.svc:3102", "logs", "loki", 3102),
        ("dashboards/base/datasources.yaml", "url: http://tempo.traces.svc:3200", "traces", "tempo", 3200)],
    RATELIMIT: [
        ("ratelimit/base/ratelimit.yaml", 'value: "ratelimit-store.ratelimit.svc:6379"', "ratelimit", "ratelimit-store", 6379)],
}


class Unreadable(AssertionError):
    pass


def render(module):
    return rendered.render(os.path.join(MODULES, module, "profiles", "local"))


def pod_template(doc):
    if doc["kind"] == "Pod":
        return doc
    if doc["kind"] == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]
    return doc["spec"]["template"]


def workloads(docs):
    """(namespace, kind, name) -> (pod labels, {port name or number: (protocol, port)}) for each workload."""
    out = {}
    for d in docs:
        if d.get("kind") in POD_KINDS:
            template = pod_template(d)
            spec = template["spec"]
            ports = {}
            for c in spec.get("initContainers", []) + spec["containers"]:
                for p in c.get("ports", []):
                    port = (p.get("protocol", "TCP"), p["containerPort"])
                    ports[p["containerPort"]] = port
                    if "name" in p:
                        ports[p["name"]] = port
            out[(d["metadata"]["namespace"], d["kind"], d["metadata"]["name"])] = (template["metadata"].get("labels", {}), ports)
    return out


def selects(selector, labels):
    """Whether a label selector selects labels. A selector this cannot read fails, never matches quietly."""
    if set(selector) - {"matchLabels"}:
        raise Unreadable(f"selector {selector}")
    return all(labels.get(k) == v for k, v in selector.get("matchLabels", {}).items())


def peer_matches(peer, own_namespace, namespace, labels):
    """Whether a policy peer, written in own_namespace, names a pod in namespace with labels."""
    if set(peer) - {"namespaceSelector", "podSelector"}:
        raise Unreadable(f"peer {peer}")
    ns = peer.get("namespaceSelector")
    if ns is None:
        in_namespace = namespace == own_namespace
    else:
        names = ns.get("matchLabels", {})
        if set(ns) != {"matchLabels"} or set(names) != {"kubernetes.io/metadata.name"}:
            raise Unreadable(f"namespace selector {ns}")
        in_namespace = names["kubernetes.io/metadata.name"] == namespace
    return in_namespace and selects(peer.get("podSelector", {}), labels)


def admits(rule_peers, rule_ports, own_namespace, namespace, labels, protocol, port):
    """Whether an ingress rule admits a pod; an omitted or empty list of peers or ports admits all."""
    peers_ok = not rule_peers or any(peer_matches(p, own_namespace, namespace, labels) for p in rule_peers)
    ports_ok = not rule_ports or any(p.get("protocol", "TCP") == protocol
                                     and isinstance(p.get("port"), int) and p["port"] <= port <= (p.get("endPort") or p["port"])
                                     for p in rule_ports)
    return peers_ok and ports_ok


def policy_types(spec):
    """policyTypes as Kubernetes defaults them when the policy omits it."""
    return spec.get("policyTypes") or (["Ingress"] + (["Egress"] if spec.get("egress") else []))


class EgressTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        modules = sorted(m for m in os.listdir(MODULES) if os.path.isdir(os.path.join(MODULES, m, "profiles", "local")))
        cls.docs = {m: render(m) for m in modules}
        cls.workloads = {}
        for m in modules:
            found = workloads(cls.docs[m])
            assert not set(found) & set(cls.workloads), set(found) & set(cls.workloads)
            cls.workloads.update(found)
        cls.services = {(d["metadata"]["namespace"], d["metadata"]["name"]): d["spec"]
                        for m in modules for d in cls.docs[m] if d.get("kind") == "Service"}
        cls.policies = [d for m in modules for d in cls.docs[m] if d.get("kind") == "NetworkPolicy"]

    def policies_for(self, key, kind):
        namespace = key[0]
        labels = self.workloads[key][0]
        return [p for p in self.policies if p["metadata"]["namespace"] == namespace
                and kind in policy_types(p["spec"]) and selects(p["spec"]["podSelector"], labels)]

    def reaches(self, key):
        """What the workload's egress policies allow, resolved to rendered workloads."""
        out = set()
        for policy in self.policies_for(key, "Egress"):
            for rule in policy["spec"].get("egress") or []:
                # An empty or missing list of peers or ports means any: never written here.
                self.assertTrue(rule.get("to"), (key, rule))
                self.assertTrue(rule.get("ports"), (key, rule))
                self.assertEqual(set(rule), {"to", "ports"}, key)
                for p in rule["ports"]:
                    self.assertEqual(set(p), {"protocol", "port"}, (key, p))
                    self.assertIsInstance(p["port"], int, (key, p))
                for peer in rule["to"]:
                    self.assertTrue(peer.get("podSelector", {}).get("matchLabels"), (key, peer))
                    if peer == DNS_PEER:
                        out |= {DNS + (p["protocol"], p["port"]) for p in rule["ports"]}
                        continue
                    found = [w for w, (labels, _) in self.workloads.items()
                             if peer_matches(peer, policy["metadata"]["namespace"], w[0], labels)]
                    self.assertTrue(found, (key, peer))
                    out |= {w + (p["protocol"], p["port"]) for w in found for p in rule["ports"]}
        return out

    def test_every_workload_of_the_limited_modules_has_one_egress_policy(self):
        keys = {k for m in LIMITED for k in workloads(self.docs[m])}
        self.assertEqual(keys, set(EXPECTED))
        for key in keys:
            self.assertEqual(len(self.policies_for(key, "Egress")), 1, key)

    def test_each_workload_reaches_exactly_its_destinations(self):
        for key, expected in EXPECTED.items():
            with self.subTest(workload=key):
                self.assertEqual(self.reaches(key), expected)

    def test_each_destination_listens_on_the_port_and_admits_the_caller(self):
        for key in EXPECTED:
            source_namespace = key[0]
            source_labels = self.workloads[key][0]
            for *destination, protocol, port in self.reaches(key):
                destination = tuple(destination)
                if destination == DNS:
                    continue
                with self.subTest(source=key, destination=destination + (port,)):
                    self.assertIn((protocol, port), self.workloads[destination][1].values())
                    ingress = self.policies_for(destination, "Ingress")
                    self.assertTrue(ingress)
                    self.assertTrue(any(
                        admits(rule.get("from"), rule.get("ports"), p["metadata"]["namespace"],
                               source_namespace, source_labels, protocol, port)
                        for p in ingress for rule in p["spec"].get("ingress") or []))

    def test_each_address_a_workload_uses_leads_to_a_port_it_may_reach(self):
        for key, addresses in ADDRESSES.items():
            for path, text, namespace, service, port in addresses:
                with self.subTest(workload=key, address=text):
                    with open(os.path.join(MODULES, path), encoding="utf-8") as f:
                        self.assertIn(text, f.read())
                    spec = self.services[(namespace, service)]
                    (entry,) = [p for p in spec["ports"] if p["port"] == port]
                    target = entry.get("targetPort", port)
                    (pod,) = [w for w, (labels, _) in self.workloads.items()
                              if w[0] == namespace and selects({"matchLabels": spec["selector"]}, labels)]
                    protocol, pod_port = self.workloads[pod][1][target]
                    self.assertEqual(entry.get("protocol", "TCP"), protocol)
                    self.assertIn(pod + (protocol, pod_port), EXPECTED[key])


class HelpersTest(unittest.TestCase):
    """The matching rules the checks above rely on, on hand-written policies."""

    def test_a_peer_without_a_namespace_is_the_policy_own_namespace(self):
        peer = {"podSelector": {"matchLabels": {"app": "a"}}}
        self.assertTrue(peer_matches(peer, "x", "x", {"app": "a", "more": "1"}))
        self.assertFalse(peer_matches(peer, "x", "y", {"app": "a"}))

    def test_a_peer_names_its_namespace_and_labels(self):
        peer = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "y"}},
                "podSelector": {"matchLabels": {"app": "a"}}}
        self.assertTrue(peer_matches(peer, "x", "y", {"app": "a"}))
        self.assertFalse(peer_matches(peer, "x", "y", {"app": "b"}))
        self.assertFalse(peer_matches(peer, "x", "x", {"app": "a"}))

    def test_selectors_it_cannot_read_fail(self):
        with self.assertRaises(Unreadable):
            peer_matches({"ipBlock": {"cidr": "0.0.0.0/0"}}, "x", "x", {})
        with self.assertRaises(Unreadable):
            selects({"matchExpressions": []}, {})
        with self.assertRaises(Unreadable):
            peer_matches({"namespaceSelector": {"matchLabels": {"team": "y"}}}, "x", "y", {})

    def test_an_ingress_rule_without_peers_or_ports_admits_all(self):
        self.assertTrue(admits(None, None, "x", "y", {}, "TCP", 1))
        self.assertTrue(admits([], [], "x", "y", {}, "TCP", 1))
        self.assertTrue(admits(None, [{"port": 1}], "x", "y", {}, "TCP", 1))
        self.assertFalse(admits(None, [{"port": 1, "protocol": "UDP"}], "x", "y", {}, "TCP", 1))
        # A range admits each port in it, both ends included.
        self.assertTrue(admits(None, [{"port": 1, "endPort": 3}], "x", "y", {}, "TCP", 1))
        self.assertTrue(admits(None, [{"port": 1, "endPort": 3}], "x", "y", {}, "TCP", 3))
        self.assertFalse(admits(None, [{"port": 1, "endPort": 3}], "x", "y", {}, "TCP", 4))
        self.assertFalse(admits(None, [{"port": "http"}], "x", "y", {}, "TCP", 1))
        self.assertTrue(admits(None, [{"port": 1, "endPort": None}], "x", "y", {}, "TCP", 1))
        self.assertFalse(admits([{"podSelector": {"matchLabels": {"app": "a"}}}], None, "x", "x", {}, "TCP", 1))

    def test_omitted_policy_types_default_as_kubernetes_does(self):
        self.assertEqual(policy_types({}), ["Ingress"])
        # Kubernetes adds Egress only for a policy with at least one egress rule.
        self.assertEqual(policy_types({"egress": []}), ["Ingress"])
        self.assertEqual(policy_types({"egress": [{}]}), ["Ingress", "Egress"])
        self.assertEqual(policy_types({"policyTypes": ["Ingress", "Egress"], "egress": []}), ["Ingress", "Egress"])
        self.assertEqual(policy_types({"policyTypes": ["Egress"]}), ["Egress"])

    def test_every_kind_of_workload_is_found(self):
        pod = {"metadata": {"labels": {"app": "p"}},
               "spec": {"containers": [{"ports": [{"name": "http", "containerPort": 80}]}]}}
        docs = [{"kind": kind, "metadata": {"namespace": "n", "name": kind.lower()}, "spec": {"template": pod}}
                for kind in ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job")] + [
            {"kind": "Deployment", "metadata": {"namespace": "n", "name": "d"}, "spec": {"template": pod}},
            {"kind": "CronJob", "metadata": {"namespace": "n", "name": "c"},
             "spec": {"jobTemplate": {"spec": {"template": pod}}}},
            dict(pod, kind="Pod", metadata={"namespace": "n", "name": "p", "labels": {"app": "p"}}),
            {"kind": "Service", "metadata": {"namespace": "n", "name": "s"}, "spec": {}},
        ]
        # A Job may share a Deployment's name; both are kept.
        docs.append({"kind": "Job", "metadata": {"namespace": "n", "name": "d"}, "spec": {"template": pod}})
        found = workloads(docs)
        self.assertEqual(set(found), {("n", "Deployment", "d"), ("n", "Job", "d"), ("n", "CronJob", "c"),
                                      ("n", "Pod", "p"), ("n", "Deployment", "deployment"),
                                      ("n", "StatefulSet", "statefulset"), ("n", "DaemonSet", "daemonset"),
                                      ("n", "ReplicaSet", "replicaset"), ("n", "Job", "job")})
        self.assertEqual(found[("n", "Deployment", "d")], ({"app": "p"}, {80: ("TCP", 80), "http": ("TCP", 80)}))


if __name__ == "__main__":
    unittest.main()
