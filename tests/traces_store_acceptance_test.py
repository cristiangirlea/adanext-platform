"""The trace store's acceptance check against a fake store: it passes on the shipped configuration and
names each difference: retention, a retention override or an override source, the times the local
limit is computed from, usage reporting, a store path off the volume, the local intake and
compaction limits, a store that wants tenants, a search that fails, and a store that is not ready or
not reachable."""
import gc
import http.server
import importlib.util
import io
import os
import socket
import threading
import time
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "traces_store_acceptance", os.path.join(ROOT, "modules", "traces", "tests", "store_acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

# Shaped like the pinned store's /status/config (four-space indents, lists of maps, the same keys in
# several sections), cut to the sections the check reads and their neighbours.
CONFIG = """target: all
block_builder:
    block:
        max_block_bytes: 20971520
    wal:
        path: /var/tempo/block-builder/traces
        ingestion_time_range_slack: 2m0s
storage:
    trace:
        wal:
            path: /var/tempo/wal
            ingestion_time_range_slack: 2m0s
        block:
            bloom_filter_false_positive: 0.01
            bloom_filter_shard_size_bytes: 102400
            parquet_dedicated_columns:
                - scope: resource
                  name: k8s.cluster.name
                  type: string
        backend: local
        local:
            path: /var/tempo/traces
overrides:
    defaults:
        ingestion:
            rate_strategy: local
            rate_limit_bytes: 7500
            burst_size_bytes: 4194304
            max_traces_per_user: 10000
        global:
            max_bytes_per_trace: 5000000
    per_tenant_override_config: ""
    per_tenant_override_period: 10s
    user_configurable_overrides:
        enabled: false
        poll_interval: 1m0s
usage_report:
    reporting_enabled: false
backend_scheduler:
    provider:
        retention:
            interval: 1h0m0s
        compaction:
            measure_interval: 1m0s
            compaction:
                compaction_window: 1h0m0s
                block_retention: 72h0m0s
                compacted_block_retention: 1h0m0s
            max_compaction_level: 2
    local_work_path: /var/tempo
backend_worker:
    compaction:
        compaction_window: 1h0m0s
        block_retention: 72h0m0s
        compacted_block_retention: 1h0m0s
live_store:
    wal:
        path: /var/tempo/live-store/traces
        ingestion_time_range_slack: 2m0s
    complete_block_timeout: 20m0s
    block_reclaim_grace: 2m0s
    shutdown_marker_dir: /var/tempo/live-store/shutdown-marker
    flush_check_period: 5s
    flush_op_timeout: 5m0s
    max_trace_live: 30s
    max_trace_idle: 5s
    max_block_duration: 5m0s
    max_block_bytes: 52428800
"""


# Marks the part of a cut-off answer that arrived; the check must never print it.
PARTIAL = "partial-answer-marker "


class Gone:
    """The handler's writer for a client that has already gone: every write raises `error`."""

    def __init__(self, wfile, error):
        self.wfile, self.error = wfile, error

    @property
    def closed(self):
        return self.wfile.closed

    def write(self, data):
        raise self.error()

    def flush(self):
        pass

    def close(self):
        self.wfile.close()


class Store:
    # Seconds a connection may sit idle, so close() never waits on a request that never ends.
    IDLE = 2

    def __init__(self, config=CONFIG, ready=200, search=200, search_delay=0, write_error=None, cut_off=(), garbled=()):
        answers = {"/ready": (ready, "ready"), "/status/config": (200, config),
                   "/api/search?limit=1": (search, '{"traces":[],"metrics":{}}' if search == 200 else "no org id")}

        self.accepted = threading.Event()  # set once a handler has a connection
        accepted = self.accepted

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = Store.IDLE

            def setup(self):
                super().setup()
                accepted.set()

            def do_GET(self):
                if self.path.startswith("/api/search"):
                    time.sleep(search_delay)
                if write_error:
                    self.wfile = Gone(self.wfile, write_error)
                status, body = answers.get(self.path, (404, "not found"))
                if self.path in cut_off:
                    body = PARTIAL + body
                data = body.encode()
                try:
                    if self.path in garbled:
                        self.wfile.write(b"not a status line\r\n\r\n")
                        return
                    self.send_response(status)
                    # A cut-off answer announces more than it sends.
                    self.send_header("content-length", str(len(data) + (10 if self.path in cut_off else 0)))
                    self.end_headers()
                    self.wfile.write(data)
                except ConnectionError:
                    pass  # the check stopped waiting, as the timeout tests make it

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = False  # close() waits for every answer, late ones too
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class TracesStoreAcceptanceTest(unittest.TestCase):
    def run_against(self, **kwargs):
        store = Store(**kwargs)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acceptance.main(["--tempo", store.url])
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
                ("                block_retention: 72h0m0s", "                block_retention: 336h0m0s",
                 "backend_scheduler.provider.compaction.compaction.block_retention is '336h0m0s'"),
                ("        block_retention: 72h0m0s\n        compacted", "        block_retention: 24h0m0s\n        compacted",
                 "backend_worker.compaction.block_retention is '24h0m0s'"),
                ("                compacted_block_retention: 1h0m0s", "                compacted_block_retention: 24h0m0s",
                 "compaction.compacted_block_retention is '24h0m0s'"),
                ("        compacted_block_retention: 1h0m0s\nlive", "        compacted_block_retention: 2h0m0s\nlive",
                 "backend_worker.compaction.compacted_block_retention is '2h0m0s'"),
                ("                compaction_window: 1h0m0s", "                compaction_window: 24h0m0s",
                 "compaction.compaction_window is '24h0m0s'"),
                ("        compaction_window: 1h0m0s\n        block", "        compaction_window: 4h0m0s\n        block",
                 "backend_worker.compaction.compaction_window is '4h0m0s'"),
                ("            interval: 1h0m0s", "            interval: 24h0m0s",
                 "backend_scheduler.provider.retention.interval is '24h0m0s'"),
                ("    max_block_duration: 5m0s", "    max_block_duration: 1h0m0s", "live_store.max_block_duration"),
                ("    max_block_bytes: 52428800", "    max_block_bytes: 1048576", "live_store.max_block_bytes"),
                ("            bloom_filter_false_positive: 0.01", "            bloom_filter_false_positive: 0.0001",
                 "storage.trace.block.bloom_filter_false_positive is '0.0001'"),
                ("            bloom_filter_shard_size_bytes: 102400", "            bloom_filter_shard_size_bytes: 1048576",
                 "storage.trace.block.bloom_filter_shard_size_bytes is '1048576'"),
                ("    max_trace_live: 30s", "    max_trace_live: 1h0m0s", "live_store.max_trace_live"),
                ("    max_trace_idle: 5s", "    max_trace_idle: 1h0m0s", "live_store.max_trace_idle"),
                ("    flush_check_period: 5s", "    flush_check_period: 1h0m0s", "live_store.flush_check_period"),
                ("    flush_op_timeout: 5m0s", "    flush_op_timeout: 1h0m0s", "live_store.flush_op_timeout"),
                ('    per_tenant_override_config: ""', "    per_tenant_override_config: /tmp/overrides.yaml",
                 "overrides.per_tenant_override_config is '/tmp/overrides.yaml'"),
                ("    user_configurable_overrides:\n        enabled: false", "    user_configurable_overrides:\n        enabled: true",
                 "overrides.user_configurable_overrides.enabled is 'true'"),
                ("    complete_block_timeout: 20m0s", "    complete_block_timeout: 1h0m0s", "complete_block_timeout"),
                ("    block_reclaim_grace: 2m0s", "    block_reclaim_grace: 1h0m0s", "block_reclaim_grace"),
                ("        path: /var/tempo/live-store/traces\n        ingestion_time_range_slack: 2m0s",
                 "        path: /var/tempo/live-store/traces\n        ingestion_time_range_slack: 1h0m0s",
                 "live_store.wal.ingestion_time_range_slack is '1h0m0s'"),
                ("    reporting_enabled: false", "    reporting_enabled: true", "usage_report.reporting_enabled is 'true'"),
                ("        backend: local", "        backend: s3", "storage.trace.backend is 's3'"),
                ("            path: /var/tempo/traces", "            path: /tmp/traces", "storage.trace.local.path"),
                ("            path: /var/tempo/wal", "            path: /tmp/wal", "storage.trace.wal.path"),
                ("        path: /var/tempo/live-store/traces", "        path: /tmp/live", "live_store.wal.path"),
                ("    shutdown_marker_dir: /var/tempo/live-store/shutdown-marker", "    shutdown_marker_dir: /tmp/m",
                 "live_store.shutdown_marker_dir"),
                ("        path: /var/tempo/block-builder/traces", "        path: /tmp/bb", "block_builder.wal.path"),
                ("    local_work_path: /var/tempo", "    local_work_path: /tmp", "backend_scheduler.local_work_path"),
                ("            rate_limit_bytes: 7500", "            rate_limit_bytes: 30000000",
                 "overrides.defaults.ingestion.rate_limit_bytes is '30000000'"),
                ("            burst_size_bytes: 4194304", "            burst_size_bytes: 30000000",
                 "overrides.defaults.ingestion.burst_size_bytes is '30000000'"),
                ("            max_compaction_level: 2", "            max_compaction_level: 0",
                 "backend_scheduler.provider.compaction.max_compaction_level is '0'")):
            with self.subTest(new=new):
                self.assertEqual(CONFIG.count(old), 1, old)
                self.assertFails(expected, config=CONFIG.replace(old, new))

    def test_a_key_in_another_section_or_a_list_does_not_count(self):
        # The live store's slack moved to the block builder: the check must not read that one.
        config = CONFIG.replace("        path: /var/tempo/live-store/traces\n        ingestion_time_range_slack: 2m0s\n",
                                "        path: /var/tempo/live-store/traces\n")
        self.assertNotEqual(config, CONFIG)
        self.assertFails("live_store.wal.ingestion_time_range_slack is None", config=config)
        # A setting written inside a list item is not the section's own.
        old = "        backend: local\n"
        config = CONFIG.replace(old, "").replace("                  type: string\n",
                                                  "                  type: string\n                  backend: local\n")
        self.assertEqual(CONFIG.count(old), 1)
        self.assertFails("storage.trace.backend is None", config=config)

    def test_a_retention_override_fails(self):
        # The worker uses a nonzero override in place of the configured retention.
        config = CONFIG.replace("        global:\n", "        compaction:\n            block_retention: 336h0m0s\n        global:\n")
        self.assertNotEqual(config, CONFIG)
        self.assertFails("overrides.defaults.compaction.block_retention is set", config=config)

    def test_a_store_that_wants_tenants_fails(self):
        self.assertFails("the store expects tenants", search=401)

    def test_a_failed_search_is_named_as_such(self):
        code, text = self.run_against(search=503)
        self.assertEqual(code, 1, text)
        self.assertIn("/api/search?limit=1: answered 503", text)
        self.assertNotIn("tenants", text)

    def test_a_search_that_times_out_is_named_as_such(self):
        store = Store(search_delay=2)
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.object(acceptance, "TIMEOUT", 0.5), redirect_stdout(out), redirect_stderr(err):
            try:
                code = acceptance.main(["--tempo", store.url])
                gc.collect()  # closes the abandoned connection now, not whenever the collector runs
            finally:
                store.close()  # waits for the late answer, so anything it prints is captured
        text = out.getvalue() + err.getvalue()
        self.assertEqual(code, 1, text)
        self.assertIn("/api/search?limit=1: cannot read it (TimeoutError)", text)
        self.assertNotIn("tenants", text)
        self.assertNotIn("Traceback", text)

    def test_the_store_ignores_a_connection_the_client_closed(self):
        # The error the operating system reports when the store answers a client that is gone.
        for error in (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            with self.subTest(error=error.__name__):
                store = Store(write_error=error)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    try:
                        code = acceptance.main(["--tempo", store.url])
                    finally:
                        store.close()  # the handler has finished, so anything it prints is captured
                text = out.getvalue() + err.getvalue()
                self.assertEqual(code, 1, text)
                self.assertIn("/ready: cannot read it", text)
                self.assertNotIn("Traceback", text)

    def test_a_cut_off_answer_is_named_as_such(self):
        for path in ("/ready", "/status/config", "/api/search?limit=1"):
            with self.subTest(path=path):
                code, text = self.run_against(cut_off={path})
                self.assertEqual(code, 1, text)
                self.assertIn(f"{path}: cannot read it (IncompleteRead)", text)
                self.assertNotIn("tenants", text)
                self.assertNotIn(PARTIAL.strip(), text)
                self.assertNotIn("Traceback", text)

    def test_a_malformed_answer_is_named_as_such(self):
        code, text = self.run_against(garbled={"/status/config"})
        self.assertEqual(code, 1, text)
        self.assertIn("/status/config: cannot read it (BadStatusLine)", text)
        self.assertNotIn("Traceback", text)

    def test_closing_the_store_does_not_wait_on_an_unfinished_request(self):
        store = Store()
        closer = threading.Thread(target=lambda: (store.close(), closed.append(True)), daemon=True)
        closed = []
        # Until the closer runs, the test closes the store; after, only the closer does, within its bound.
        self.addCleanup(lambda: closer.ident is None and store.close())
        client = socket.create_connection(("127.0.0.1", store.server.server_port))
        self.addCleanup(client.close)  # runs first, so a stalled handler ends
        client.sendall(b"GET /ready HTTP/1.1\r\n")  # and never the rest
        self.assertTrue(store.accepted.wait(5), "the store never took the connection")
        closer.start()
        closer.join(Store.IDLE + 5)
        self.assertEqual(closed, [True], "close() did not return while a request was unfinished")

    def test_a_store_that_is_not_ready_fails(self):
        self.assertFails("/ready: answered 503", ready=503)

    def test_an_unreachable_store_fails(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acceptance.main(["--tempo", "http://127.0.0.1:1"])
        self.assertEqual(code, 1)
        self.assertIn("cannot read it", err.getvalue())


if __name__ == "__main__":
    unittest.main()
