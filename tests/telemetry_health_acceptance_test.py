"""The health metrics' acceptance check against a fake metrics store: it passes on good data and
names each problem: a component with no current sample, one that is down, health series that
stopped, a missing required family, a replica missing its own series or reporting a bad value, a
metric outside the listed families, a label nobody has checked, a route that is not a template, and
a store it cannot read or whose answer is cut off."""
import http.server
import importlib.util
import io
import json
import os
import re
import threading
import unittest
import unittest.mock
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "health_acceptance", os.path.join(ROOT, "modules", "telemetry", "tests", "health_acceptance.py"))
health = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(health)


def target(job, instance):
    return {"job": job, "instance": instance}


# What the store held in a run of the pinned components: per job, `up`, a scrape series and its
# required families, with the labels they carried.
GOOD = [
    dict(target("collector", "127.0.0.1:8888"), __name__="up"),
    dict(target("collector", "127.0.0.1:8888"), __name__="otelcol_process_uptime_total"),
    dict(target("collector", "127.0.0.1:8888"), __name__="otelcol_receiver_accepted_metric_points_total",
         receiver="prometheus/health", transport="http"),
    dict(target("collector", "127.0.0.1:8888"), __name__="otelcol_receiver_refused_metric_points_total",
         receiver="prometheus/health", transport="http"),
    dict(target("collector", "127.0.0.1:8888"), __name__="otelcol_exporter_queue_size",
         data_type="logs", exporter="otlp_http/logs"),
    dict(target("collector", "127.0.0.1:8888"), __name__="otelcol_exporter_sent_metric_points_total",
         exporter="otlp_http/metrics", server_address="prometheus.metrics.svc", server_port="9090",
         url_path="/api/v1/otlp/v1/metrics"),
    dict(target("metrics-store", "10.43.0.10:9090"), __name__="up"),
    dict(target("metrics-store", "10.43.0.10:9090"), __name__="prometheus_ready"),
    dict(target("metrics-store", "10.43.0.10:9090"), __name__="prometheus_tsdb_head_series"),
    dict(target("metrics-store", "10.43.0.10:9090"), __name__="prometheus_tsdb_storage_blocks_bytes"),
    dict(target("metrics-store", "10.43.0.10:9090"), __name__="prometheus_build_info", branch="HEAD",
         goarch="amd64", goos="linux", goversion="go1.27.3", revision="abc", tags="netgo", version="3.16.0"),
    dict(target("metrics-store", "10.43.0.10:9090"), __name__="scrape_duration_seconds"),
    dict(target("log-store", "10.43.0.11:3100"), __name__="up"),
    dict(target("log-store", "10.43.0.11:3100"), __name__="loki_build_info", version="3.7.11"),
    dict(target("log-store", "10.43.0.11:3100"), __name__="loki_ingester_wal_disk_usage_percent"),
    dict(target("log-store", "10.43.0.11:3100"), __name__="loki_ingester_flush_queue_length"),
    dict(target("log-store", "10.43.0.11:3100"), __name__="loki_discarded_samples_total", format="otlp",
         reason="greater_than_max_sample_age", retention_hours="168", tenant="fake"),
    dict(target("trace-store", "10.43.0.12:3101"), __name__="up"),
    dict(target("trace-store", "10.43.0.12:3101"), __name__="tempo_build_info", version="3.1.2"),
    dict(target("trace-store", "10.43.0.12:3101"), __name__="tempo_live_store_ready"),
    dict(target("trace-store", "10.43.0.12:3101"), __name__="tempo_live_store_complete_queue_length"),
    dict(target("trace-store-volume", "10.43.0.12:9100"), __name__="up"),
    dict(target("trace-store-volume", "10.43.0.12:9100"), __name__="node_filesystem_avail_bytes",
         device="/dev/sde", device_error="", fstype="ext4", mountpoint="/var/tempo"),
    dict(target("trace-store-volume", "10.43.0.12:9100"), __name__="node_filesystem_size_bytes",
         device="/dev/sde", device_error="", fstype="ext4", mountpoint="/var/tempo"),
    dict(target("trace-store", "10.43.0.12:3101"), __name__="target_info", server_address="10.43.0.12",
         server_port="3101", url_scheme="http"),
    # Two replicas each of Keycloak and of its PostgreSQL, with the labels the pinned images carry.
    *(s for i in ("10.42.0.20:9000", "10.42.1.20:9000") for s in (
        dict(target("identity", i), __name__="up"),
        dict(target("identity", i), __name__="http_server_requests_seconds_count", method="POST",
             outcome="SUCCESS", status="200", uri="/realms/{realm}/protocol/{protocol}/token"),
        dict(target("identity", i), __name__="agroal_available_count", datasource="default"),
        dict(target("identity", i), __name__="agroal_awaiting_count", datasource="default"))),
    *(s for i in ("10.42.0.30:9187", "10.42.1.30:9187") for s in (
        dict(target("identity-database", i), __name__="up"),
        dict(target("identity-database", i), __name__="cnpg_collector_up", cluster="keycloak-db"),
        dict(target("identity-database", i), __name__="cnpg_pg_replication_in_recovery"),
        dict(target("identity-database", i), __name__="cnpg_pg_wal_receiver_streaming"),
        dict(target("identity-database", i), __name__="cnpg_pg_database_size_bytes", datname="keycloak"),
        dict(target("identity-database", i), __name__="cnpg_collector_pg_wal", value="size"),
        dict(target("identity-database", i), __name__="cnpg_identity_backup_verified_seconds"))),
    # The rate-limit service, as the pinned image names its histograms.
    dict(target("ratelimit", "10.42.0.40:9090"), __name__="up"),
    dict(target("ratelimit", "10.42.0.40:9090"), __name__="ratelimit_service_response_time_seconds_count",
         grpc_method="ShouldRateLimit"),
    dict(target("ratelimit", "10.42.0.40:9090"), __name__="ratelimit_redis_cmd_time_seconds_bucket", pool="redis_pool",
         le="0.005"),
    *(dict(target("access", i), __name__=name) for i in ("10.42.0.50:9090", "10.42.1.50:9090")
      for name in ("up", "access_audit_free_bytes", "access_audit_size_bytes", "access_audit_healthy")),
]


VOLUMES = [dict(target("identity-volume", "10.0.0.1:10250"), __name__=f"kubelet_volume_stats_{gauge}_bytes",
                persistentvolumeclaim=f"keycloak-db-{claim}")
           for claim in (1, 3) for gauge in ("available", "capacity")]
GOOD.extend(VOLUMES)


# The routes the pinned Keycloak counted in a live run (its sign-in, account, admin console and theme
# routes, and those the identity and dashboards modules' admin tools call).
LIVE_ROUTES = [
    "/admin/realms", "/admin/realms/{realm}", "/admin/realms/{realm}/authentication/flows",
    "/admin/realms/{realm}/authentication/flows/{flowAlias}/executions",
    "/admin/realms/{realm}/authentication/flows/{flowAlias}/executions/execution",
    "/admin/realms/{realm}/authentication/required-actions/{alias}", "/admin/realms/{realm}/client-scopes",
    "/admin/realms/{realm}/client-scopes/{client-scope-id}/protocol-mappers/models", "/admin/realms/{realm}/clients",
    "/admin/realms/{realm}/clients/{client-uuid}/client-secret",
    "/admin/realms/{realm}/clients/{client-uuid}/default-client-scopes",
    "/admin/realms/{realm}/clients/{client-uuid}/optional-client-scopes",
    "/admin/realms/{realm}/clients/{client-uuid}/protocol-mappers/models",
    "/admin/realms/{realm}/clients/{client-uuid}/roles", "/admin/realms/{realm}/identity-provider/import-config",
    "/admin/realms/{realm}/identity-provider/instances", "/admin/realms/{realm}/identity-provider/instances/{alias}",
    "/admin/realms/{realm}/identity-provider/instances/{alias}/mappers", "/admin/realms/{realm}/users/profile",
    "/admin/{realm}/console", "/health/ready", "/metrics", "/realms/{realm}/.well-known/{alias}",
    "/realms/{realm}/account", "/realms/{realm}/protocol/{protocol}", "/realms/{realm}/protocol/{protocol}/auth",
    "/realms/{realm}/protocol/{protocol}/token", "/resources/{version}/{themeType}/{themeName}/{path:.*}",
    "NOT_FOUND", "REDIRECTION",
]


def matches(selector, s):
    """Enough of PromQL's selectors for the check's queries: an optional name, then `=` and `!~`
    matchers."""
    name = re.match(r"(\w*)", selector).group(1)
    if name and s.get("__name__") != name:
        return False
    if any(re.fullmatch(v, s.get(k, "")) for k, v in re.findall(r'(\w+)!~"([^"]*)"', selector)):
        return False
    return all(s.get(k, "") == v for k, v in re.findall(r'(\w+)="([^"]*)"', selector))


class Store:
    """A fake store: every series is current unless its name is in `stale`, whose series it lists
    but has no recent sample for. A series' value is 1 (0 for a job in `down`) unless its `_value`
    says otherwise."""

    def __init__(self, data, down=(), stale=(), status=200, rules=("access",)):
        store = self
        self.data, self.down, self.stale, self.status = data, set(down), set(stale), status

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(url.query)
                if url.path == "/api/v1/query":
                    found = [{"metric": {k: v for k, v in s.items() if k != "_value"},
                              "value": [0, s.get("_value", "0" if s["job"] in store.down else "1")]}
                             for s in store.data if matches(query["query"][0], s)
                             and s["__name__"] not in store.stale]
                    data = {"resultType": "vector", "result": found}
                elif url.path == "/api/v1/rules":
                    data = {"groups": [{} if name is None else {"name": name} for name in rules]}
                else:
                    data = [s for s in store.data if matches(query["match[]"][0], s)]
                body = json.dumps({"status": "success", "data": data}).encode()
                self.send_response(store.status)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class HealthAcceptanceTest(unittest.TestCase):
    def run_against(self, data, *args, **kwargs):
        store = Store(data, **kwargs)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = health.main(["--prometheus", store.url, *args])
        return code, out.getvalue() + err.getvalue()

    def test_volume_samples_need_two_distinct_claims_and_a_pair_on_the_same_node(self):
        for rows in ([], VOLUMES[:2], VOLUMES[:3] + [dict(VOLUMES[3], instance="10.0.0.2:10250")],
                     VOLUMES[:2] + [dict(m, instance="10.0.0.2:10250") for m in VOLUMES[:2]]):
            self.assertIn("missing paired measurements", self.run_against(GOOD[:-4] + rows)[1])

    def test_bad_volume_values_and_unexpected_labels_fail(self):
        for value in ("0", "-1", "NaN", "Inf", "unknown"):
            self.assertIn("invalid byte count", self.run_against(GOOD[:-1] + [dict(VOLUMES[-1], _value=value)])[1])
        for extra in (dict(path="extra"), dict(persistentvolumeclaim="other"), dict(__name__="extra")):
            self.assertIn("unexpected series", self.run_against(GOOD + [dict(VOLUMES[0], **extra)])[1])
        self.assertEqual(self.run_against([dict(VOLUMES[0], _value="0")] + GOOD[:-4] + VOLUMES[1:])[0], 0)

    def test_good_data_passes(self):
        code, text = self.run_against(GOOD)
        self.assertEqual(code, 0, text)
        self.assertIn("PASS collector, metrics-store, log-store, trace-store, trace-store-volume, identity, "
                      "identity-database, ratelimit, access", text)

    def test_the_access_module_may_be_absent_but_not_unhealthy(self):
        rest = [s for s in GOOD if s["job"] != "access"]
        mine = [s for s in GOOD if s["job"] == "access"]
        code, text = self.run_against(rest, rules=("identity",))
        self.assertEqual(code, 0, text)
        passed, skipped = text.strip().splitlines()
        self.assertNotIn("access", passed)
        self.assertEqual(skipped, "SKIP access: the module is not installed")
        for name in (None, "", ["access"]):
            code, text = self.run_against(rest, rules=("identity", name))
            self.assertEqual(code, 1)
            self.assertIn("unexpected answer for the rules", text)
        # Installed, by its rules, with no replica to scrape.
        code, text = self.run_against(rest)
        self.assertEqual(code, 1)
        self.assertIn("access: no current sample", text)
        code, text = self.run_against(rest + [s for s in mine if s["instance"] == "10.42.0.50:9090"])
        self.assertEqual(code, 1)
        self.assertIn("access: 1 of its 2 replicas scraped", text)
        code, text = self.run_against(rest + [
            dict(s, _value="0") if s["__name__"] == "access_audit_healthy" else s for s in mine])
        self.assertEqual(code, 1)
        self.assertIn("access: access_audit_healthy is 0", text)

    def test_the_store_s_own_alert_series_are_not_a_job_s_metrics(self):
        # A firing or pending alert on a health job is stored as ALERTS with that job's label.
        alerts = [dict(target("log-store", "10.43.0.11:3100"), __name__=n, alertname="LogStoreDiscarding",
                       alertstate="pending", severity="warning") for n in ("ALERTS", "ALERTS_FOR_STATE")]
        code, text = self.run_against(GOOD + alerts)
        self.assertEqual(code, 0, text)

    def test_a_job_missing_one_of_its_replicas_fails(self):
        # One Keycloak replica scraped of two: the other is gone, or its Service does not list it.
        data = [s for s in GOOD if not (s["job"] == "identity" and s["instance"] == "10.42.1.20:9000")]
        code, text = self.run_against(data)
        self.assertEqual(code, 1, text)
        self.assertIn("FAIL identity: 1 of its 2 replicas scraped", text)
        self.assertNotIn("identity-database", text)

    def test_one_replica_s_series_do_not_stand_in_for_another_s(self):
        # Both replicas are up, but one sends none of its health.
        data = [s for s in GOOD if not (s["job"] == "identity-database" and s["instance"] == "10.42.1.30:9187"
                                        and s["__name__"] != "up")]
        code, text = self.run_against(data)
        self.assertEqual(code, 1, text)
        self.assertIn("identity-database: no current cnpg_collector_up, cnpg_pg_replication_in_recovery, "
                      "cnpg_pg_wal_receiver_streaming, cnpg_pg_database_size_bytes, cnpg_collector_pg_wal "
                      "from 10.42.1.30:9187", text)
        self.assertNotIn("10.42.0.30:9187", text)

    def test_postgresql_down_behind_an_answering_instance_manager_fails(self):
        data = [dict(s, _value="0") if s["__name__"] == "cnpg_collector_up" and s["instance"] == "10.42.0.30:9187"
                else s for s in GOOD]
        code, text = self.run_against(data)
        self.assertEqual(code, 1, text)
        self.assertIn("identity-database: cnpg_collector_up is 0 at 10.42.0.30:9187, not 1", text)

    def test_a_suffixed_series_does_not_stand_in_for_a_gauge(self):
        for job, name in [(j, n) for j, names in health.GAUGES.items() for n in names]:
            with self.subTest(name=name):
                instance = next(s["instance"] for s in GOOD if s["job"] == job)
                data = [dict(s, __name__=name + "_count") if s["__name__"] == name and s["instance"] == instance
                        else s for s in GOOD]
                code, text = self.run_against(data)
                self.assertEqual(code, 1, text)
                self.assertIn(f"{job}: no current {name} from {instance}", text)

    def test_the_gauges_are_required_families(self):
        for job, names in health.GAUGES.items():
            for name in names:
                self.assertIn(name, health.REQUIRED[job])

    def test_each_job_has_its_own_label_keys(self):
        # Keycloak's route label on a store's metric, or a store's labels on Keycloak's, fail.
        for extra, job in (({"__name__": "prometheus_ready", "uri": "/realms/{realm}"}, "metrics-store"),
                           ({"__name__": "agroal_available_count", "mountpoint": "/"}, "identity"),
                           ({"__name__": "cnpg_collector_up", "uri": "/realms/{realm}"}, "identity-database")):
            with self.subTest(job=job):
                instance = next(s["instance"] for s in GOOD if s["job"] == job)
                key = (set(extra) - {"__name__"}).pop()
                code, text = self.run_against(GOOD + [dict(target(job, instance), **extra)])
                self.assertEqual(code, 1, text)
                self.assertIn(f"{job}: labels nobody has checked: {key}", text)

    def test_a_route_that_is_not_a_template_fails_without_showing_it(self):
        for uri in ("/realms/acme/account", "/realms/acme", "/zz-probe/abc?x=1", "/realms//account", "",
                    "/resources/build/acme/custom/logo.png", "/admin/acme/console", "/acme",
                    "/realms/{realm}/account/logo.png", "/health/acme", "/realms/{realm}/account/acme",
                    "/admin/realms/{realm}/acme", "/resources/{version}/acme", "/realms/acme/{realm}",
                    "/metrics/ready", "/health/ready/ready", "/{realm}/account", "realms/{realm}",
                    "/admin/acme", "/admin/realms/acme/users", "/resources/{version}/login/acme.css",
                    "/realms/{realm}//account", "/realms/{realm}/protocol/{protocol}/acme"):
            with self.subTest(uri=uri):
                bad = dict(target("identity", "10.42.0.20:9000"), __name__="http_server_requests_seconds_count",
                           method="GET", outcome="CLIENT_ERROR", status="404", uri=uri)
                code, text = self.run_against(GOOD + [bad])
                self.assertEqual(code, 1, text)
                self.assertIn("identity: routes that are not a template: 1 (values not shown)", text)
                if uri:
                    self.assertNotIn(uri, text)

    def test_keycloak_s_route_templates_and_fallbacks_pass(self):
        # Every route the pinned Keycloak counted in a live run: sign-in and account requests, its
        # admin console, a theme resource, and the identity and dashboards modules' admin tools.
        for uri in LIVE_ROUTES + ["UNKNOWN", "root", "/health", "/health/live", "/admin",
                                  "/admin/realms/{realm}/users/{user-id}/groups"]:
            with self.subTest(uri=uri):
                self.assertTrue(health.is_route(uri), uri)
                ok = dict(target("identity", "10.42.0.20:9000"), __name__="http_server_requests_seconds_count",
                          method="GET", outcome="SUCCESS", status="200", uri=uri)
                code, text = self.run_against(GOOD + [ok])
                self.assertEqual(code, 0, text)

    def test_the_route_words_are_the_pinned_keycloak_s(self):
        path = os.path.join(ROOT, "modules", "telemetry", "tests", "keycloak-route-words.txt")
        with open(path, encoding="utf-8") as f:
            lines = f.read().split("\n")
        with open(os.path.join(ROOT, "modules", "identity", "base", "keycloak.yaml"), encoding="utf-8") as f:
            image = re.search(r"image: (quay\.io/keycloak/keycloak:[0-9.]+)@", f.read()).group(1)
        # A Keycloak upgrade without new words fails here: regenerate them (route_words.py).
        self.assertTrue(lines[0].endswith(f"from the @Path values in {image}"), lines[0])
        words = [w for w in lines if w and not w.startswith("#")]
        self.assertEqual(words, sorted(set(words)))
        self.assertEqual(set(words), set(health.ROUTE_WORDS))
        for w in words:
            self.assertNotIn("/", w)
            self.assertFalse(health.route_words.is_template(w), w)
        self.assertGreater(len(words), 200)

    def test_a_component_with_no_current_sample_fails(self):
        code, text = self.run_against([s for s in GOOD if s["job"] != "log-store"])
        self.assertEqual(code, 1)
        self.assertIn("log-store: no current sample", text)

    def test_a_component_that_is_down_fails(self):
        code, text = self.run_against(GOOD, down={"trace-store"})
        self.assertEqual(code, 1)
        self.assertIn("trace-store: down at 10.43.0.12:3101", text)

    def test_up_with_only_old_health_series_fails(self):
        # The store still lists them, but they stopped: `up` alone does not pass.
        code, text = self.run_against(GOOD, stale={"otelcol_exporter_queue_size", "prometheus_tsdb_head_series"})
        self.assertEqual(code, 1)
        self.assertIn("collector: no current otelcol_exporter_queue_size", text)
        self.assertIn("metrics-store: no current prometheus_tsdb_head_series", text)

    def test_a_missing_required_family_fails(self):
        code, text = self.run_against([s for s in GOOD if s["__name__"] != "otelcol_receiver_refused_metric_points_total"])
        self.assertEqual(code, 1)
        self.assertIn("collector: no current otelcol_receiver_refused_metric_points", text)

    def test_a_metric_outside_the_listed_families_fails(self):
        # Including names a prefix would take: a store's request metrics and the one carrying a
        # client's user agent.
        for job, name in (("log-store", "loki_distributor_lag_ms_total"),
                          ("log-store", "loki_request_duration_seconds_bucket"),
                          ("collector", "agentgateway_requests_total"),
                          ("collector", "otelcol_processor_incoming_items_total"),
                          ("metrics-store", "prometheus_http_requests_total")):
            with self.subTest(name=name):
                instance = next(s["instance"] for s in GOOD if s["job"] == job)
                code, text = self.run_against(GOOD + [dict(target(job, instance), __name__=name)])
                self.assertEqual(code, 1)
                self.assertIn(f"{job}: metrics its job does not allow: {name}", text)

    def test_a_label_nobody_has_checked_fails(self):
        for label in ("user", "company", "url_query", "route", "userAgent"):
            with self.subTest(label=label):
                code, text = self.run_against(GOOD + [dict(GOOD[7], **{label: "x"})])
                self.assertEqual(code, 1)
                self.assertIn(f"metrics-store: labels nobody has checked: {label}", text)

    def test_an_unreadable_or_cut_off_answer_is_named(self):
        code, text = self.run_against(GOOD, status=503)
        self.assertEqual(code, 1)
        self.assertIn("/api/v1/query: cannot read it (HTTPError)", text)
        store = Store(GOOD)
        self.addCleanup(store.close)
        with unittest.mock.patch.object(health.urllib.request, "urlopen",
                                        side_effect=health.http.client.IncompleteRead(b"{")):
            with self.assertRaisesRegex(health.Failed, r"cannot read it \(IncompleteRead\)"):
                health.check(store.url)

    def test_its_families_are_written_out(self):
        for job in health.JOBS:
            for name in health.FAMILIES[job]:
                self.assertRegex(name, r"^[a-z_]+$", job)
            for name in health.REQUIRED[job]:
                self.assertIn(name, health.FAMILIES[job])
