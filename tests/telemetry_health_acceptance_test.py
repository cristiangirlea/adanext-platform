"""The health metrics' acceptance check against a fake metrics store: it passes on good data and
names each problem: a component with no current sample, one that is down, health series that
stopped, a missing required family, a metric outside the listed families, a label nobody has
checked, and a store it cannot read or whose answer is cut off."""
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
]


def matches(selector, s):
    """Enough of PromQL's selectors for the check's queries: an optional name, then `=` matchers."""
    name = re.match(r"(\w*)", selector).group(1)
    if name and s.get("__name__") != name:
        return False
    return all(s.get(k, "") == v for k, v in re.findall(r'(\w+)="([^"]*)"', selector))


class Store:
    """A fake store: every series is current unless its name is in `stale`, whose series it lists
    but has no recent sample for."""

    def __init__(self, data, down=(), stale=(), status=200):
        store = self
        self.data, self.down, self.stale, self.status = data, set(down), set(stale), status

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(url.query)
                if url.path == "/api/v1/query":
                    found = [{"metric": s, "value": [0, "0" if s["job"] in store.down else "1"]}
                             for s in store.data if matches(query["query"][0], s)
                             and s["__name__"] not in store.stale]
                    data = {"resultType": "vector", "result": found}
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

    def test_good_data_passes(self):
        code, text = self.run_against(GOOD)
        self.assertEqual(code, 0, text)
        self.assertIn("PASS collector, metrics-store, log-store, trace-store, trace-store-volume", text)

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
