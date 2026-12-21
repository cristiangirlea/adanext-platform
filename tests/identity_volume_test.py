"""Rendered identity storage and the separate node reader form one measurement path."""
import json
from pathlib import Path
import re
import sys
import subprocess
import unittest

import rendered

MODULES = Path(__file__).resolve().parents[1] / "modules"


class VolumeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = rendered.render(MODULES / "telemetry/profiles/local")
        cls.workload = rendered.find(cls.docs, "DaemonSet", "identity-volume", "telemetry")
        cls.pod = cls.workload["spec"]["template"]["spec"]
        cls.reader, = cls.pod["containers"]

    def test_only_the_volume_reader_gets_the_kubelet_role(self):
        role = rendered.find(self.docs, "ClusterRole", "platform-identity-volume")
        self.assertEqual(role["rules"], [{"apiGroups": [""], "resources": ["nodes/metrics"], "verbs": ["get"]}])
        binding = rendered.find(self.docs, "ClusterRoleBinding", "platform-identity-volume")
        self.assertEqual(binding["roleRef"], {"name": role["metadata"]["name"], "kind": "ClusterRole",
                                              "apiGroup": "rbac.authorization.k8s.io"})
        self.assertEqual(binding["subjects"], [{"name": "identity-volume", "kind": "ServiceAccount",
                                                "namespace": "telemetry"}])
        self.assertEqual(self.pod["serviceAccountName"], "identity-volume")
        self.assertFalse(self.pod["automountServiceAccountToken"])
        self.assertNotIn("hostNetwork", self.pod)
        volume, = self.pod["volumes"]
        self.assertEqual(volume["projected"]["sources"], [
            {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}},
            {"configMap": {"name": "kube-root-ca.crt", "items": [{"key": "ca.crt", "path": "ca.crt"}]}}])
        self.assertEqual(self.reader["volumeMounts"], [{"name": volume["name"], "mountPath": "/access",
                                                       "readOnly": True}])
        self.assertTrue(self.pod["securityContext"]["runAsNonRoot"])
        self.assertTrue(self.reader["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(self.reader["securityContext"]["capabilities"], {"drop": ["ALL"]})

    def test_one_verified_local_target_only_two_gauges_for_the_database(self):
        collector = rendered.find(self.docs, "Deployment", "otel-collector", "telemetry")
        self.assertEqual(self.reader["image"], collector["spec"]["template"]["spec"]["containers"][0]["image"])
        self.assertEqual(self.reader["args"], ["--config=env:VOLUME_CONFIG"])
        env = {e["name"]: e for e in self.reader["env"]}
        self.assertLess(list(env).index("NODE_IP"), list(env).index("VOLUME_CONFIG"))
        self.assertEqual(env["NODE_IP"]["valueFrom"]["fieldRef"]["fieldPath"], "status.hostIP")
        config = json.loads(env["VOLUME_CONFIG"]["value"])
        self.assertEqual(list(config["receivers"]), ["prometheus"])
        job, = config["receivers"]["prometheus"]["config"]["scrape_configs"]
        self.assertEqual(job["job_name"], "identity-volume")
        self.assertEqual(job["static_configs"], [{"targets": ["$(NODE_IP):10250"]}])
        self.assertEqual((job["scheme"], job["metrics_path"], job["follow_redirects"]), ("https", "/metrics", False))
        self.assertEqual(job["tls_config"], {"ca_file": "/access/ca.crt"})
        self.assertEqual(job["authorization"], {"credentials_file": "/access/token"})
        keep, labels = job["metric_relabel_configs"]
        self.assertEqual(keep["action"], "keep")
        self.assertEqual(keep["source_labels"], ["__name__", "namespace", "persistentvolumeclaim"])
        self.assertEqual(labels, {"action": "labelkeep", "regex": "__name__|job|instance|persistentvolumeclaim"})
        for gauge in ("available", "capacity", "used"):
            for ns in ("keycloak", "other"):
                for claim in ("keycloak-db-1", "keycloak-db-23", "keycloak-db-1-wal", "other-1"):
                    sample = f"kubelet_volume_stats_{gauge}_bytes;{ns};{claim}"
                    self.assertEqual(bool(re.fullmatch(keep["regex"], sample)),
                                     gauge != "used" and ns == "keycloak" and claim in ("keycloak-db-1", "keycloak-db-23"))
        # Scrape bookkeeping such as up is generated after metric relabeling.
        self.assertEqual(config["processors"]["filter"], {
            "error_mode": "propagate",
            "metrics": {"metric": ['name != "kubelet_volume_stats_available_bytes" and '
                                   'name != "kubelet_volume_stats_capacity_bytes"']}})
        self.assertEqual(config["exporters"], {"otlp_http": {
            "metrics_endpoint": "http://prometheus.metrics.svc:9090/api/v1/otlp/v1/metrics"}})
        self.assertEqual(config["service"]["pipelines"], {"metrics": {
            "receivers": ["prometheus"], "processors": ["memory_limiter", "filter"], "exporters": ["otlp_http"]}})

    def test_local_claims_request_filesystem_metrics(self):
        docs = rendered.render(MODULES / "identity/profiles/local")
        db = rendered.find(docs, "Cluster", "keycloak-db", "keycloak")
        self.assertEqual(db["spec"]["inheritedMetadata"]["annotations"]["volumeType"], "local")


class NodePolicyTest(unittest.TestCase):
    def render(self, *addresses):
        return subprocess.run([sys.executable, "-IB", MODULES / "telemetry/admin/volume_nodes.py", *addresses],
                              capture_output=True, text=True, timeout=15)

    def test_k3d_readers_can_reach_only_the_reviewed_node_ports(self):
        result = self.render("10.0.0.12", "172.20.0.5", "192.168.10.3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "identity-volume-nodes", "namespace": "telemetry"},
            "spec": {"podSelector": {"matchLabels": {"app": "identity-volume"}},
                     "policyTypes": ["Egress"],
                     "egress": [{"ports": [{"protocol": "TCP", "port": 10250}],
                                 "to": [{"ipBlock": {"cidr": "10.0.0.12/32"}},
                                        {"ipBlock": {"cidr": "172.20.0.5/32"}},
                                        {"ipBlock": {"cidr": "192.168.10.3/32"}}]}]}})

    def test_k3d_refuses_empty_duplicate_or_non_node_input_without_partial_output(self):
        for args in [(), ("10.0.0.1", "10.0.0.1"), ("10.0.0.1", "10.0.0.0/8"), ("::1",),
                     ("127.0.0.1",), ("169.254.1.1",), ("192.0.2.1",), ("host.invalid",), ("",)]:
            with self.subTest(args=args):
                result = self.render(*args)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("private IPv4", result.stderr)


if __name__ == "__main__":
    unittest.main()
