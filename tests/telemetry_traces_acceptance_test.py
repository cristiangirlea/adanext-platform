"""The trace acceptance check against a fake trace store: it passes on guarded traces and names
each problem: no trace, a call without company, a query string, a credential-like key, a token-like
value, a scope the guard did not fix, and a store it cannot read."""
import copy
import http.server
import importlib.util
import io
import json
import os
import threading
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "traces_acceptance", os.path.join(ROOT, "modules", "telemetry", "tests", "traces_acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhbGljZSJ9.c2lnbmF0dXJl"


def attrs(**kv):
    return [{"key": k.replace("__", "."), "value": {"intValue" if isinstance(v, int) else "stringValue": v}}
            for k, v in kv.items()]


# What the guarded pipeline stored for one call at the pinned versions (shape taken from the store).
GOOD = {"trace": {"resourceSpans": [{
    "resource": {"attributes": attrs(service__name="agentgateway", service__version="1.8.1")},
    "scopeSpans": [{"scope": {"name": "gateway"}, "spans": [
        {"spanId": "AQ==", "name": "GET /*", "kind": "SPAN_KIND_SERVER",
         "attributes": attrs(company="acme", jwt__sub="alice", url__path="/mcp",
                             gen_ai__usage__input_tokens=12, http__response__status_code=200)},
        {"spanId": "Ag==", "parentSpanId": "AQ==", "name": "GET backend:8000", "kind": "SPAN_KIND_CLIENT",
         "attributes": attrs(http__path="/mcp", agentgateway__user="alice@example.invalid")}]}]}]}}


class Store:
    """A fake trace store: search returns the given ids; each trace returns its body."""

    def __init__(self, traces, status=200):
        store = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                if url.path == "/api/search":
                    body = {"traces": [{"traceID": i, "rootServiceName": "agentgateway"} for i in traces]}
                elif url.path.startswith("/api/v2/traces/"):
                    body = traces.get(url.path.rsplit("/", 1)[1], {})
                else:
                    body = {}
                data = json.dumps(body).encode()
                self.send_response(store.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.status = status
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def changed(change):
    body = copy.deepcopy(GOOD)
    change(body["trace"]["resourceSpans"][0])
    return body


def server_span(batch):
    return batch["scopeSpans"][0]["spans"][0]


class TracesAcceptanceTest(unittest.TestCase):
    def run_against(self, traces, status=200):
        store = Store(traces, status)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = acceptance.main(["--tempo", store.url])
        return code, out.getvalue() + err.getvalue()

    def assertFails(self, body, expected):
        code, text = self.run_against({"0af7651916cd43dd8448eb211c80319c": GOOD, "1b": body})
        self.assertEqual(code, 1, text)
        self.assertIn(expected, text)
        self.assertNotIn("PASS", text)

    def test_guarded_traces_pass(self):
        code, text = self.run_against({"0af7651916cd43dd8448eb211c80319c": GOOD})
        self.assertEqual(code, 0, text)
        self.assertIn("PASS", text)

    def test_no_recent_trace_fails(self):
        code, text = self.run_against({})
        self.assertEqual(code, 1)
        self.assertIn("no gateway trace in the last 15 minutes", text)

    def test_a_call_without_company_fails(self):
        def drop(batch):
            span = server_span(batch)
            span["attributes"] = [a for a in span["attributes"] if a["key"] != "company"]
        self.assertFails(changed(drop), "has no company")

    def test_a_trace_without_the_calls_span_fails(self):
        self.assertFails(changed(lambda b: b["scopeSpans"][0]["spans"].pop(0)), "no span for the call itself")

    def test_a_query_string_fails(self):
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(attrs(url__query="x=1"))),
                         "keeps the query or an error text")
        self.assertFails(changed(lambda b: b["scopeSpans"][0]["spans"][1]["attributes"].extend(
            attrs(http__path="/mcp?x=1"))), "keeps a query string in http.path")
        self.assertFails(changed(lambda b: server_span(b).update(name="GET /mcp?x=1")),
                         "keeps a query string in its name")

    def test_a_credential_like_key_fails(self):
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(
            attrs(http__request__header__authorization="x"))), "span 1 keeps a key that looks like a credential")
        self.assertFails(changed(lambda b: b["resource"]["attributes"].extend(attrs(api_key="x"))),
                         "a resource attribute looks like a credential")
        self.assertFails(changed(lambda b: server_span(b).update(events=[{"attributes": attrs(cookie="x")}])),
                         "span 1 keeps a key that looks like a credential")
        # Flattened lists keep their index: token.0 is still a credential.
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(attrs(token__0="x"))),
                         "span 1 keeps a key that looks like a credential")

    def test_a_token_like_value_fails(self):
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(attrs(note=f"Bearer {JWT}"))),
                         "span 1 has a token-like value")
        self.assertFails(changed(lambda b: b["resource"]["attributes"].extend(attrs(note=JWT))),
                         "a resource attribute has a token-like value")

    def test_a_query_in_a_resource_uri_or_on_the_resource_fails(self):
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(
            attrs(mcp__resource__uri="https://example.invalid/report?api_key=x"))),
            "keeps a query string in mcp.resource.uri")
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(attrs(url__path="/mcp?x=1"))),
                         "keeps a query string in url.path")
        self.assertFails(changed(lambda b: b["resource"]["attributes"].extend(attrs(url__query="x=1"))),
                         "a resource attribute looks like a credential or a query")

    def test_a_camel_case_credential_key_fails(self):
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(attrs(accessToken="x"))),
                         "span 1 keeps a key that looks like a credential")

    def test_a_scope_the_guard_did_not_fix_fails(self):
        self.assertFails(changed(lambda b: b["scopeSpans"][0].update(scope={"name": "agentgateway"})),
                         "a scope the guard did not set")

    def test_a_status_text_fails(self):
        # A denied call's status text can quote the resource it asked for.
        self.assertFails(changed(lambda b: server_span(b).update(
            status={"code": "STATUS_CODE_ERROR", "message": "denied: report?api_key=x"})), "span 1 keeps its status text")

    def test_error_texts_fail_and_the_error_type_stays(self):
        for key in ("error", "error__0", "error__message", "error__0__message", "mcp__error__message",
                    "mcp__error__message__0", "url__query__0"):
            self.assertFails(changed(lambda b, k=key: server_span(b)["attributes"].extend(attrs(**{k: "x"}))),
                             "span 1 keeps the query or an error text")
        body = changed(lambda b: server_span(b).update(status={"code": "STATUS_CODE_ERROR"}) or
                       server_span(b)["attributes"].extend(attrs(error__type="500")))
        code, text = self.run_against({"0af7651916cd43dd8448eb211c80319c": body})
        self.assertEqual(code, 0, text)

    def test_a_named_field_on_the_resource_fails(self):
        for key in ("url__query__0", "error__message"):
            self.assertFails(changed(lambda b, k=key: b["resource"]["attributes"].extend(attrs(**{k: "x"}))),
                             "a resource attribute looks like a credential or a query")

    def test_every_value_is_read_when_keys_repeat(self):
        # A later event, or a repeated span key, with the same name must not hide an earlier value.
        self.assertFails(changed(lambda b: server_span(b).update(events=[
            {"attributes": attrs(note=JWT)}, {"attributes": attrs(note="plain")}])), "span 1 has a token-like value")
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(
            attrs(note=JWT) + attrs(note="plain"))), "span 1 has a token-like value")
        self.assertFails(changed(lambda b: server_span(b)["attributes"].extend(
            attrs(url__path="/mcp?x=1") + attrs(url__path="/mcp"))), "keeps a query string in url.path")

    def test_its_named_fields_are_the_collectors(self):
        with open(acceptance.CONFIG, encoding="utf-8") as f:
            groups = json.load(f)["processors"]["transform/secrets"]["trace_statements"]
        for group, context in ((groups[0], "resource"), (groups[2], "span")):
            self.assertIn(f'delete_matching_keys({context}.attributes, "{acceptance.NAMED.pattern}")',
                          group["statements"])

    def test_nothing_from_a_span_is_printed(self):
        canary = "c4nary"
        def plant(b):
            span = server_span(b)
            span["name"] = f"GET /{canary}?{canary}=1"
            span["attributes"].extend(attrs(**{f"{canary}_token": "x", "note": f"{canary} {JWT}"}))
            span["status"] = {"message": canary}
        code, text = self.run_against({"1b": changed(plant)})
        self.assertEqual(code, 1, text)
        self.assertNotIn(canary, text)
        self.assertNotIn(JWT, text)

    def test_a_trace_id_that_is_not_hex_fails_without_echoing_it(self):
        code, text = self.run_against({"../c4nary": GOOD})
        self.assertEqual(code, 1)
        self.assertIn("without a valid id (result 1)", text)
        self.assertNotIn("c4nary", text)

    def test_a_store_it_cannot_read_fails(self):
        code, text = self.run_against({"0a": GOOD}, status=503)
        self.assertEqual(code, 1)
        self.assertIn("cannot read /api/search", text)

    def test_an_unexpected_answer_fails_without_echoing_it(self):
        code, text = self.run_against({"0a": ["c4nary"]})
        self.assertEqual(code, 1)
        self.assertIn("unexpected answer for /api/v2/traces/0a", text)
        self.assertNotIn("c4nary", text)

    def test_an_empty_trace_fails(self):
        code, text = self.run_against({"0a": {"trace": {}}})
        self.assertEqual(code, 1)
        self.assertIn("no spans in the store's answer", text)

    def test_the_patterns_are_the_collectors(self):
        cred, token = acceptance.patterns()
        self.assertTrue(cred.search("http.request.header.authorization"))
        self.assertIsNone(cred.search("gen_ai.usage.input_tokens"))
        self.assertTrue(token.search(JWT))


if __name__ == "__main__":
    unittest.main()
