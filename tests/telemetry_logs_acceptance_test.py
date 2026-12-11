"""The log acceptance check against a fake log store: it passes on guarded lines, reads the whole
window page by page, and names each problem without printing what a line holds: no line, a line
without company, a query (in a field or in the text), a credential-like key, a token-like value, a
scope the guard did not fix, too many lines, and a store it cannot read or does not understand."""
import http.server
import importlib.util
import io
import json
import os
import threading
import time
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "logs_acceptance", os.path.join(ROOT, "modules", "telemetry", "tests", "logs_acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJl"
# A stream as the pinned store returned it for a guarded line (names with "_" for ".").
GOOD = {"service_name": "agentgateway", "scope_name": "gateway", "company": "acme", "jwt_sub": "alice",
        "url_path": "/mcp", "http_response_status_code": "200", "agentgateway_user": "alice@example.invalid",
        "detected_level": "info"}


def entry(fields=None, text="GET /mcp 200", age=1, **changes):
    s = dict(GOOD if fields is None else fields)
    s.update(changes)
    return (time.time_ns() - age * 10**9, text, s)


class Store:
    """Answers query_range like the store: newest first within [start, end), at most limit lines,
    grouped by stream. It records each request and refuses one it does not expect."""

    def __init__(self, entries, status=200, body=None):
        store = self
        self.requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                store.requests.append((url.path, q))
                if store.body is not None:
                    return self.answer(store.status, store.body)
                if url.path != "/loki/api/v1/query_range" or q.get("query") != '{service_name="agentgateway"}' \
                        or q.get("direction") != "backward":
                    return self.answer(400, {"status": "error"})
                start, end, limit = int(q["start"]), int(q["end"]), int(q["limit"])
                picked = sorted((e for e in entries if start <= e[0] < end), key=lambda e: -e[0])[:limit]
                streams = {}
                for ts, text, fields in picked:
                    key = json.dumps(fields, sort_keys=True)
                    streams.setdefault(key, {"stream": fields, "values": []})["values"].append([str(ts), text])
                self.answer(store.status, {"status": "success",
                                           "data": {"resultType": "streams", "result": list(streams.values())}})

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.status, self.body = status, body
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class LogsAcceptanceTest(unittest.TestCase):
    def run_against(self, entries, status=200, body=None, minutes=None):
        store = Store(entries, status, body)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        args = ["--loki", store.url] + (["--minutes", str(minutes)] if minutes else [])
        with redirect_stdout(out), redirect_stderr(err):
            code = acceptance.main(args)
        return code, out.getvalue() + err.getvalue(), store

    def assertFails(self, bad, expected):
        code, text, _ = self.run_against([entry(), bad])
        self.assertEqual(code, 1, text)
        self.assertIn(expected, text)
        self.assertNotIn("PASS", text)
        return text

    def test_guarded_lines_pass(self):
        code, text, store = self.run_against([entry(), entry(company="unknown", url_path="/anon", text="GET /anon 401")])
        self.assertEqual(code, 0, text)
        self.assertIn("PASS", text)
        path, q = store.requests[0]
        self.assertEqual(path, "/loki/api/v1/query_range")
        self.assertEqual(int(q["end"]) - int(q["start"]), 15 * 60 * 10**9)

    def test_the_window_follows_minutes(self):
        old = entry(age=10 * 60)  # ten minutes ago: outside a five-minute window
        code, text, store = self.run_against([old], minutes=5)
        self.assertEqual(code, 1)
        self.assertIn("no gateway log line in the last 5 minutes", text)
        q = store.requests[0][1]
        self.assertEqual(int(q["end"]) - int(q["start"]), 5 * 60 * 10**9)

    def test_no_recent_line_fails(self):
        code, text, _ = self.run_against([])
        self.assertEqual(code, 1)
        self.assertIn("no gateway log line in the last 15 minutes", text)

    def test_a_line_without_company_fails(self):
        self.assertFails(entry({k: v for k, v in GOOD.items() if k != "company"}), "has no company")

    def test_a_query_fails(self):
        self.assertFails(entry(url_query="x=1"), "keeps url_query")
        self.assertFails(entry(url_full="https://example.invalid/mcp?x=1"), "keeps a query string in url_full")
        self.assertFails(entry(mcp_resource_uri="file:///r?x=1"), "keeps a query string in mcp_resource_uri")
        self.assertFails(entry(url_path="/mcp?x=1"), "keeps a query string in url_path")

    def test_a_query_in_the_text_fails_without_printing_it(self):
        text = self.assertFails(entry(text="GET /mcp?api_key=opaque-canary 200"), "keeps a query string in its text")
        self.assertNotIn("opaque-canary", text)

    def test_a_credential_like_key_fails(self):
        for key in ("http_request_header_authorization", "accessToken", "token_0", "nested_session_token_1"):
            with self.subTest(key=key):
                self.assertFails(entry(**{key: "x"}), "keeps a key that looks like a credential")
        self.assertFails(entry(url_query_0="x=1"), "keeps url_query")

    def test_a_literal_underscore_key_passes(self):
        # "token_type" may have been written with "_" by its sender; only a list index reads as dotted.
        code, text, _ = self.run_against([entry(token_type="bearer-kind", gen_ai_usage_input_tokens="12")])
        self.assertEqual(code, 0, text)

    def test_a_key_is_never_printed(self):
        text = self.assertFails(entry(**{"authorization_opaque-canary": "x"}), "looks like a credential")
        self.assertNotIn("opaque-canary", text)

    def test_a_token_like_value_fails_without_printing_it(self):
        text = self.assertFails(entry(note=f"Bearer {JWT}"), "token-like value in a field")
        self.assertNotIn(JWT[:20], text)
        text = self.assertFails(entry(text=f"{JWT} GET /mcp 200"), "token-like value in its text")
        self.assertNotIn(JWT[:20], text)

    def test_a_scope_the_guard_did_not_fix_fails(self):
        self.assertFails(entry(scope_name="agentgateway.access"), "a scope the guard did not set")

    def test_every_page_is_read(self):
        # A bad line older than the first two pages still fails the check.
        lines = [entry(age=1 + i // 100) for i in range(2 * acceptance.PAGE + 5)]
        lines.append(entry(url_query="x=1", age=600))
        code, text, store = self.run_against(lines)
        self.assertEqual(code, 1, text)
        self.assertIn("keeps url_query", text)
        self.assertGreaterEqual(len(store.requests), 3)

    def test_a_full_page_at_one_instant_fails(self):
        # Every line at one instant fills each page alike, so older lines could never be reached.
        ts = time.time_ns() - 10**9
        with mock.patch.object(acceptance, "PAGE", 20):
            code, text, _ = self.run_against([(ts, f"GET /{i} 200", dict(GOOD, url_path=f"/{i}")) for i in range(20)])
        self.assertEqual(code, 1, text)
        self.assertIn("at least 20 lines share one instant, so not every line could be read", text)

    def test_too_many_lines_fail(self):
        with mock.patch.object(acceptance, "MAX_LINES", 50), mock.patch.object(acceptance, "PAGE", 20):
            code, text, _ = self.run_against([entry(age=1 + i) for i in range(60)])
        self.assertEqual(code, 1)
        self.assertIn("more than 50 gateway log lines", text)

    def test_a_store_it_cannot_read_fails(self):
        code, text, _ = self.run_against([entry()], status=503)
        self.assertEqual(code, 1)
        self.assertIn("cannot read the store", text)

    def test_an_unexpected_answer_fails_cleanly_without_echoing_it(self):
        good = {"status": "success", "data": {"result": []}}
        for result in ([{"stream": []}], [{"stream": GOOD, "values": [["1"]]}],
                       [{"stream": GOOD, "values": [["x", "GET / 200"]]}],
                       [{"stream": GOOD, "values": [["1\u00b2", "GET / 200"]]}],
                       [{"stream": GOOD, "values": [["1", {"secret": "opaque-canary"}]]}]):
            body = dict(good, data={"result": result})
            code, text, _ = self.run_against([], body=body)
            self.assertEqual(code, 1, result)
            self.assertIn("unexpected", text)
            self.assertNotIn("opaque-canary", text)
            self.assertNotIn("Traceback", text)
        for body in ([], {"status": "error", "error": "opaque-canary"}):
            code, text, _ = self.run_against([], body=body)
            self.assertEqual(code, 1, body)
            self.assertIn("unexpected answer", text)
            self.assertNotIn("opaque-canary", text)

    def test_the_patterns_are_the_collectors(self):
        cred, token = acceptance.patterns()
        self.assertTrue(cred.search("http_request_header_authorization"))
        self.assertIsNone(cred.search("gen_ai_usage_input_tokens"))
        self.assertTrue(token.search(JWT))


if __name__ == "__main__":
    unittest.main()
