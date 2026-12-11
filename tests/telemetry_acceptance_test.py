"""The telemetry acceptance check against a fake metrics store: it passes on good data and names
each problem: no data, a series without company, a label the guard does not allow, target_info
carrying the source's labels, a metric the collector should not keep, and a store it cannot read."""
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
    "telemetry_acceptance", os.path.join(ROOT, "modules", "telemetry", "tests", "acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

GOOD = [
    {"__name__": "agentgateway_requests_total", "job": "gateway", "instance": "10.0.0.5:15020",
     "company": "acme", "method": "POST", "status": "200"},
    {"__name__": "agentgateway_requests_total", "job": "gateway", "instance": "10.0.0.5:15020",
     "company": "unknown", "method": "POST", "status": "401"},
    {"__name__": "target_info", "job": "gateway", "instance": "10.0.0.5:15020",
     "server_address": "10.0.0.5", "server_port": "15020", "url_scheme": "http"},
    {"__name__": "up", "job": "gateway", "instance": "10.0.0.5:15020"},
    {"__name__": "agentgateway_request_duration_seconds_bucket", "job": "gateway",
     "instance": "10.0.0.5:15020", "company": "acme", "le": "0.5"},
]


def matches(selector, s):
    """Enough of PromQL's series selectors for the check's own queries: an optional metric name,
    then label matchers."""
    name = re.match(r"(\w*)", selector).group(1)
    if name and s.get("__name__") != name:
        return False
    for name, op, value in re.findall(r'(\w+)(=~|=)"([^"]*)"', selector):
        have = s.get(name, "")
        if op == "=" and have != value:
            return False
        if op == "=~" and not re.fullmatch(value, have):
            return False
    return True


class Store:
    def __init__(self, data, status=200, fresh=True):
        self.data, self.status, self.fresh = data, status, fresh
        store = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                query = urllib.parse.parse_qs(url.query)
                if url.path == "/api/v1/query":
                    # An instant query: the matching series, if the store has fresh samples.
                    found = [{"metric": s, "value": [0, "1"]} for s in store.data
                             if store.fresh and matches(query["query"][0], s)]
                    body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": found}}).encode()
                else:
                    found = [s for s in store.data if matches(query["match[]"][0], s)]
                    body = json.dumps({"status": "success", "data": found}).encode()
                self.send_response(store.status)
                self.send_header("Content-Type", "application/json")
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


class AcceptanceTest(unittest.TestCase):
    def run_against(self, data, status=200, fresh=True):
        store = Store(data, status, fresh)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acceptance.main(["--prometheus", store.url])
        return code, out.getvalue() + err.getvalue()

    def test_good_data_passes(self):
        code, text = self.run_against(GOOD)
        self.assertEqual(code, 0, text)
        self.assertIn("PASS", text)

    def test_old_series_without_a_current_sample_fail(self):
        code, text = self.run_against(GOOD, fresh=False)
        self.assertEqual(code, 1)
        self.assertIn("no current agentgateway_requests_total sample", text)

    def test_no_gateway_metrics_fails(self):
        code, text = self.run_against([GOOD[3]])
        self.assertEqual(code, 1)
        self.assertIn("no gateway metrics", text)

    def test_a_request_series_without_company_fails(self):
        bad = dict(GOOD[0])
        del bad["company"]
        code, text = self.run_against([bad] + GOOD[1:])
        self.assertEqual(code, 1)
        self.assertIn("no company label", text)

    def test_a_user_label_fails_once_per_metric(self):
        for label in ("user", "email", "sub", "session_id"):
            code, text = self.run_against([dict(GOOD[0], **{label: "alice"}), dict(GOOD[1], **{label: "bob"})] + GOOD[2:])
            self.assertEqual(code, 1, label)
            self.assertEqual(text.count(f"agentgateway_requests_total carries labels the guard does not allow: {label}\n"), 1, text)

    def test_target_info_with_the_sources_labels_fails(self):
        code, text = self.run_against(GOOD[:2] + [dict(GOOD[2], email="alice@example.invalid")] + GOOD[3:])
        self.assertEqual(code, 1)
        self.assertIn("target_info carries labels from the source: email", text)

    def test_a_metric_from_outside_the_gateway_fails(self):
        code, text = self.run_against(GOOD + [{"__name__": "evil_total", "job": "gateway", "instance": "x"}])
        self.assertEqual(code, 1)
        self.assertIn("should not keep: evil_total", text)

    def test_an_answer_that_is_not_an_object_fails_cleanly(self):
        store = Store(GOOD)
        self.addCleanup(store.close)
        for answer in ([], "x", None):
            with unittest.mock.patch.object(acceptance.json, "load", return_value=answer):
                with self.assertRaisesRegex(acceptance.Failed, "unexpected answer"):
                    acceptance.series(store.url, "up")
                with self.assertRaisesRegex(acceptance.Failed, "unexpected answer"):
                    acceptance.current(store.url, "up")

    def test_only_a_current_request_sample_counts(self):
        # A current sample of another metric does not stand in for the requests.
        code, text = self.run_against([s for s in GOOD if s["__name__"] != "agentgateway_requests_total"]
                                      + [dict(GOOD[0], __name__="agentgateway_requests")])
        self.assertEqual(code, 1)
        self.assertIn("no current agentgateway_requests_total sample", text)

    def test_a_store_it_cannot_read_fails(self):
        code, text = self.run_against(GOOD, status=503)
        self.assertEqual(code, 1)
        self.assertIn("cannot read series", text)

    def test_the_allow_list_is_the_collectors(self):
        guard = acceptance.guard()
        self.assertTrue(guard.fullmatch("company"))
        self.assertIsNone(guard.fullmatch("email"))


if __name__ == "__main__":
    unittest.main()
