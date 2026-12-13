"""The log store's acceptance check against a fake store: it passes on the shipped configuration and
names each difference: retention, compactor, usage reporting, a store path off the volume, the local
intake limit, a store that wants tenants, and a store that is not ready or not reachable."""
import http.server
import importlib.util
import io
import os
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "store_acceptance", os.path.join(ROOT, "modules", "logs", "tests", "store_acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

# Shaped like the pinned store's /config: same keys in other sections and deeper levels, which the
# check must not read.
CONFIG = """target: all
server:
  http_listen_port: 3100
storage_config:
  filesystem:
    directory: /loki/chunks
  tsdb_shipper:
    active_index_directory: /loki/tsdb-shipper-active
    cache_location: /loki/tsdb-shipper-cache
ingester:
  chunk_idle_period: 30m0s
  max_chunk_age: 2h0m0s
  wal:
    enabled: true
    dir: /loki/wal
common:
  path_prefix: /loki
  storage:
    filesystem:
      chunks_directory: /loki/chunks
      rules_directory: /loki/rules
  ring:
    kvstore:
      store: inmemory
compactor:
  working_directory: /loki/compactor
  retention_enabled: true
  retention_delete_delay: 2h0m0s
  delete_request_store: filesystem
limits_config:
  ingestion_rate_mb: 0.012
  ingestion_burst_size_mb: 4
  retention_period: 1w
  per_tenant_override_config: ""
table_manager:
  retention_deletes_enabled: false
  retention_period: 0s
analytics:
  reporting_enabled: false
  usage_stats_url: https://example.invalid/report
"""


class Store:
    def __init__(self, config=CONFIG, ready=200, labels=200):
        answers = {"/ready": (ready, "ready"), "/config": (200, config),
                   "/loki/api/v1/labels": (labels, '{"status":"success","data":["service_name"]}'
                                           if labels == 200 else "no org id")}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = answers.get(self.path, (404, "not found"))
                data = body.encode()
                self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class StoreAcceptanceTest(unittest.TestCase):
    def run_against(self, **kwargs):
        store = Store(**kwargs)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acceptance.main(["--loki", store.url])
        return code, out.getvalue() + err.getvalue()

    def assertFails(self, expected, **kwargs):
        code, text = self.run_against(**kwargs)
        self.assertEqual(code, 1, text)
        self.assertIn(expected, text)
        self.assertNotIn("PASS", text)

    def test_the_shipped_configuration_passes(self):
        code, text = self.run_against()
        self.assertEqual(code, 0, text)
        self.assertIn("PASS", text)

    def test_each_difference_fails(self):
        for old, new, expected in (
                ("  retention_period: 1w", "  retention_period: 1d", "limits_config.retention_period is '1d'"),
                ("  retention_enabled: true", "  retention_enabled: false", "compactor.retention_enabled is 'false'"),
                ("  reporting_enabled: false", "  reporting_enabled: true", "analytics.reporting_enabled is 'true'"),
                ("  path_prefix: /loki", "  path_prefix: /tmp/loki", "common.path_prefix is '/tmp/loki'"),
                ("  working_directory: /loki/compactor", "  working_directory: /tmp", "compactor.working_directory"),
                # The prefix unchanged, the chunks elsewhere.
                ("      chunks_directory: /loki/chunks", "      chunks_directory: /tmp/chunks",
                 "common.storage.filesystem.chunks_directory is '/tmp/chunks'"),
                ("    directory: /loki/chunks", "    directory: /tmp/chunks", "storage_config.filesystem.directory"),
                ("      rules_directory: /loki/rules", "      rules_directory: /tmp/rules", "rules_directory"),
                ("  ingestion_rate_mb: 0.012", "  ingestion_rate_mb: 4", "limits_config.ingestion_rate_mb is '4'"),
                ("  ingestion_burst_size_mb: 4", "  ingestion_burst_size_mb: 6", "ingestion_burst_size_mb is '6'"),
                ("    dir: /loki/wal", "    dir: /tmp/wal", "ingester.wal.dir is '/tmp/wal'"),
                ("    active_index_directory: /loki/tsdb-shipper-active", "    active_index_directory: /tmp/i",
                 "active_index_directory"),
                ("    cache_location: /loki/tsdb-shipper-cache", "    cache_location: /tmp/c", "cache_location"),
                ("  max_chunk_age: 2h0m0s", "  max_chunk_age: 12h0m0s", "ingester.max_chunk_age"),
                ("  retention_delete_delay: 2h0m0s", "  retention_delete_delay: 24h0m0s", "retention_delete_delay")):
            with self.subTest(new=new):
                self.assertEqual(CONFIG.count(old), 1)
                self.assertFails(expected, config=CONFIG.replace(old, new))

    def test_a_key_in_another_section_does_not_count(self):
        old = "  ingestion_burst_size_mb: 4\n  retention_period: 1w\n"
        self.assertEqual(CONFIG.count(old), 1)
        config = CONFIG.replace(old, "  ingestion_burst_size_mb: 4\n").replace("retention_period: 0s", "retention_period: 1w")
        self.assertFails("limits_config.retention_period is None", config=config)

    def test_a_store_that_wants_tenants_fails(self):
        self.assertFails("the store expects tenants", labels=401)

    def test_a_store_that_is_not_ready_fails(self):
        self.assertFails("/ready: cannot read it", ready=503)

    def test_an_unreachable_store_fails(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acceptance.main(["--loki", "http://127.0.0.1:1"])
        self.assertEqual(code, 1)
        self.assertIn("cannot read it", err.getvalue())


if __name__ == "__main__":
    unittest.main()
