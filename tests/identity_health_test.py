"""The identity module's metrics, as rendered: each replica of Keycloak and of its PostgreSQL is
reachable by a headless Service that lists every ready replica, and only the telemetry collector is
admitted to those ports. The collector's health jobs scrape those names and ports, the acceptance
check expects one target per replica, and the database runs the module's query for streaming."""
import importlib.util
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.path.join(ROOT, "modules", "identity", "profiles", "local")
SPEC = importlib.util.spec_from_file_location(
    "health_acceptance", os.path.join(ROOT, "modules", "telemetry", "tests", "health_acceptance.py"))
health = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(health)
COLLECTOR = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "telemetry"}},
             "podSelector": {"matchLabels": {"app": "otel-collector"}}}
# job: (Service, the pods it selects, port name, port)
JOBS = {
    "identity": ("keycloak-metrics", {"app": "keycloak"}, "management", 9000),
    "identity-database": ("keycloak-db-metrics", {"cnpg.io/cluster": "keycloak-db", "cnpg.io/podRole": "instance"},
                          "metrics", 9187),
}


class IdentityHealthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = rendered.render(LOCAL)
        with open(os.path.join(ROOT, "modules", "telemetry", "base", "collector.json"), encoding="utf-8") as f:
            cls.jobs = {j["job_name"]: j for j in
                        json.load(f)["receivers"]["prometheus/health"]["config"]["scrape_configs"]}

    def test_each_service_is_headless_and_lists_only_ready_replicas(self):
        # Not ready (a replica without its database, a fenced or stopped instance) leaves the name,
        # so the rules count ready replicas and no stale role stands in for a live one.
        for job, (name, selector, port_name, port) in JOBS.items():
            with self.subTest(job=job):
                svc = rendered.find(self.docs, "Service", name, "keycloak")
                self.assertEqual(svc["spec"], {
                    "clusterIP": "None", "selector": selector,
                    "ports": [{"name": port_name, "port": port,
                               "targetPort": port_name if job == "identity" else port}]})

    def test_the_services_select_the_pods_that_serve_the_port(self):
        keycloak = rendered.find(self.docs, "Deployment", "keycloak", "keycloak")["spec"]["template"]
        self.assertEqual(keycloak["metadata"]["labels"], {"app": "keycloak"})
        ports = {p["name"]: p["containerPort"] for p in keycloak["spec"]["containers"][0]["ports"]}
        self.assertEqual(ports["management"], 9000)
        # The operator labels its instance pods with the cluster and podRole=instance, and serves
        # metrics on 9187 in each; nothing in the module renders those pods.
        self.assertEqual(rendered.find(self.docs, "Cluster", "keycloak-db", "keycloak")["metadata"]["name"],
                         "keycloak-db")

    def test_the_collector_scrapes_each_service_on_its_port(self):
        for job, (name, _, _, port) in JOBS.items():
            with self.subTest(job=job):
                self.assertEqual(self.jobs[job]["dns_sd_configs"], [
                    {"names": [f"{name}.keycloak.svc"], "type": "A", "port": port, "refresh_interval": "30s"}])

    def test_only_the_collector_reaches_the_metrics_ports(self):
        for policy, port in (("keycloak", 9000), ("keycloak-db", 9187)):
            with self.subTest(policy=policy):
                rules = rendered.find(self.docs, "NetworkPolicy", policy, "keycloak")["spec"]["ingress"]
                reaching = [r for r in rules if {"port": port} in r["ports"]]
                self.assertEqual(reaching, [{"from": [COLLECTOR], "ports": [{"port": port}]}])

    def test_the_database_runs_the_streaming_query(self):
        cluster = rendered.find(self.docs, "Cluster", "keycloak-db", "keycloak")["spec"]
        self.assertEqual(cluster["monitoring"], {"customQueriesConfigMap": [{"name": "keycloak-db-monitoring",
                                                                             "key": "queries"}]})
        config = rendered.find(self.docs, "ConfigMap", "keycloak-db-monitoring", "keycloak")
        self.assertEqual(config["metadata"]["labels"], {"cnpg.io/reload": ""})
        queries = rendered.parse(config["data"]["queries"])
        # The operator names it cnpg_<query>_<column>: the metric the rule and the job use.
        self.assertEqual(list(queries), ["pg_wal_receiver", "identity_backup", "identity_backup_copy"])
        self.assertEqual(queries["pg_wal_receiver"]["metrics"], [
            {"streaming": {"usage": "GAUGE",
                           "description": "1 while this replica streams from the primary; always 1 on the primary"}}])
        self.assertIn("cnpg_pg_wal_receiver_streaming", health.FAMILIES["identity-database"])
        query = queries["pg_wal_receiver"]["query"]
        self.assertIn("status OPERATOR(pg_catalog.=) 'streaming'", query)
        self.assertIn("WHEN pg_catalog.pg_is_in_recovery() THEN", query)
        self.assertIn("ELSE 1 END AS streaming", query)

    def test_the_database_reports_the_newest_verified_backup(self):
        config = rendered.find(self.docs, "ConfigMap", "keycloak-db-monitoring", "keycloak")
        backup = rendered.parse(config["data"]["queries"])["identity_backup"]
        self.assertEqual([list(m) for m in backup["metrics"]], [["verified_seconds"]])
        self.assertEqual(backup["metrics"][0]["verified_seconds"]["usage"], "GAUGE")
        name = "cnpg_identity_backup_verified_seconds"
        self.assertIn(name, health.FAMILIES["identity-database"])
        # A new platform has no backup yet, which the alert reports, not the acceptance check.
        self.assertNotIn(name, health.REQUIRED["identity-database"])
        # The row is in Keycloak's database, not the operator's default, and before the first run
        # there is no table to read.
        self.assertEqual(backup["target_databases"], ["keycloak"])
        self.assertIn("to_regclass('platform_backup.status') IS NOT NULL", backup["predicate_query"])
        self.assertIn("WHERE verified_at IS NOT NULL", backup["query"])

    def test_the_database_reports_the_newest_copy_only_once_copies_are_wanted(self):
        config = rendered.find(self.docs, "ConfigMap", "keycloak-db-monitoring", "keycloak")
        copy = rendered.parse(config["data"]["queries"])["identity_backup_copy"]
        self.assertEqual([list(m) for m in copy["metrics"]], [["data_seconds"]])
        self.assertIn("cnpg_identity_backup_copy_data_seconds", health.FAMILIES["identity-database"])
        self.assertNotIn("cnpg_identity_backup_copy_data_seconds", health.REQUIRED["identity-database"])
        self.assertEqual(copy["target_databases"], ["keycloak"])
        self.assertIn("to_regclass('platform_copy.status') IS NOT NULL", copy["predicate_query"])
        self.assertIn("COALESCE(copied_data_at, wanted_at)", copy["query"])

    def test_the_acceptance_check_expects_one_target_per_replica(self):
        keycloak = rendered.find(self.docs, "Deployment", "keycloak", "keycloak")["spec"]["replicas"]
        database = rendered.find(self.docs, "Cluster", "keycloak-db", "keycloak")["spec"]["instances"]
        docs = rendered.render(os.path.join(ROOT, "modules", "access", "profiles", "local"))
        access = rendered.find(docs, "StatefulSet", "access", "access")["spec"]["replicas"]
        self.assertEqual(health.TARGETS, {"identity": keycloak, "identity-database": database, "access": access})

    def test_the_rules_hold_the_module_s_sizes(self):
        """The rules copy three of the module's numbers: a change to one must change the rule too."""
        with open(os.path.join(ROOT, "modules", "telemetry", "base", "rules.json"), encoding="utf-8") as f:
            rules = {r["alert"]: r for g in json.load(f)["groups"] for r in g["rules"] if "alert" in r}
        deployment = rendered.find(self.docs, "Deployment", "keycloak", "keycloak")["spec"]
        cluster = rendered.find(self.docs, "Cluster", "keycloak-db", "keycloak")["spec"]
        # The dashboard estimates use against the requested size. The alert uses the filesystem.
        self.assertEqual(cluster["storage"]["size"], "1Gi")
        volume = rules["IdentityDatabaseVolumeNearlyFull"]
        self.assertIn("kubelet_volume_stats_available_bytes", volume["expr"])
        self.assertIn("kubelet_volume_stats_capacity_bytes", volume["expr"])
        self.assertIn("< 2", rules["IdentityDatabaseVolumeMetricsMissing"]["expr"])
        # The replicas: two of each, as the rule counts them.
        self.assertEqual((deployment["replicas"], cluster["instances"]), (2, 2))
        self.assertIn("< 2", rules["IdentityReplicasMissing"]["expr"])
        self.assertIn("of its 2 replicas", rules["IdentityReplicasMissing"]["annotations"]["description"])
        # The pool the description names.
        env = {e["name"]: e.get("value") for e in deployment["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["KC_DB_POOL_MAX_SIZE"], "20")
        self.assertIn("pool of 20", rules["IdentityDatabaseConnectionsExhausted"]["annotations"]["description"])
        # The health dashboard's volume panel draws the original estimate.
        with open(os.path.join(ROOT, "modules", "dashboards", "base", "dashboards", "health.json"), encoding="utf-8") as f:
            panel = [p for p in json.load(f)["panels"] if p.get("title") == "Volume used (estimate)"]
        self.assertEqual(len(panel), 1)
        estimate = panel[0]["targets"][0]["expr"]
        self.assertEqual(estimate, '(sum by (instance) (cnpg_pg_database_size_bytes{job="identity-database"})'
                         ' + sum by (instance) (cnpg_collector_pg_wal{job="identity-database",value="size"}))'
                         ' / 1073741824')
        self.assertIn("measured filesystem space", panel[0]["description"])
        self.assertNotIn("above 80%", panel[0]["description"])
        self.assertNotIn("cnpg_", volume["expr"])


if __name__ == "__main__":
    unittest.main()
