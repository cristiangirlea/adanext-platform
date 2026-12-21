"""The telemetry, metrics, traces and logs modules: every metrics pipeline passes the label guard, which
lets company through and never a label that names a user; every traces pipeline passes the secrets
guard, which removes the query, credential-like keys and token-like values, and so does every logs
pipeline; the gateway adds only company and logs no query string; each store takes writes only from the collector; and the collector reads only the gateway's
pods and takes traces only from them."""
import json
import os
import re
import subprocess
import sys
import importlib.util
import itertools
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from platformctl.settings import GATEWAY_BOUNDS  # noqa: E402
TELEMETRY = os.path.join(ROOT, "modules", "telemetry")
METRICS = os.path.join(ROOT, "modules", "metrics")
TRACES = os.path.join(ROOT, "modules", "traces")
LOGS = os.path.join(ROOT, "modules", "logs")
_SPEC = importlib.util.spec_from_file_location("traces_store_check", os.path.join(TRACES, "tests", "store_acceptance.py"))
STORE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(STORE)
GUARD = "transform/labels"
HEALTH = "transform/health"
_HSPEC = importlib.util.spec_from_file_location("health_check", os.path.join(TELEMETRY, "tests", "health_acceptance.py"))
HEALTH_CHECK = importlib.util.module_from_spec(_HSPEC)
_HSPEC.loader.exec_module(HEALTH_CHECK)
# Each health job's store Service (namespace, name, port); None for the collector itself.
HEALTH_SERVICES = {"collector": None, "metrics-store": ("metrics", "prometheus", 9090), "trace-store-volume": ("traces", "tempo", 9100),
                   "log-store": ("logs", "loki", 3100), "trace-store": ("traces", "tempo", 3101),
                   "access": ("access", "access-metrics", 9090)}
SECRETS = "transform/secrets"
# The guard's patterns, exactly as collector.json holds them (character classes, no escapes). A key
# that ends in "token" also matches with what was flattened below it ("token.0", "token.value").
CRED = "(?i)(authorization|cookie|passw|secret|api[_.-]?key|credential|bearer|token([.]|$))"
JWT = "eyJ[A-Za-z0-9_-]+[.][A-Za-z0-9_-]+[.][A-Za-z0-9_-]*"
# The log and trace exporters batch by encoded bytes, within their stores' local bursts.
BATCH = {"batch": {"sizer": "bytes", "min_size": 262144, "max_size": 3145728, "flush_timeout": "5s"}}
# Access log keys the gateway writes at the pinned version that must survive the log guard: all of
# them but the query, the resource URI and the error texts, which the policy removes, and the two
# model timing fields whose names end in "token" (agw.ai.time_per_output_token,
# agw.ai.time_to_first_token), which the guard cannot tell from a credential.
LOG_KEYS = ["a2a.context.id", "a2a.method", "a2a.response.error_code", "a2a.response.outcome",
            "a2a.result.kind", "a2a.task.state", "agw.ai.guardrails", "agw.ai.original_model",
            "agw.ai.usage.cost.total", "duration", "endpoint", "gen_ai.embeddings.dimension.count",
            "gen_ai.operation.name", "gen_ai.prompt.name", "gen_ai.provider.name",
            "gen_ai.request.encoding_formats", "gen_ai.request.frequency_penalty",
            "gen_ai.request.max_tokens", "gen_ai.request.model", "gen_ai.request.presence_penalty",
            "gen_ai.request.seed", "gen_ai.request.temperature", "gen_ai.request.top_p",
            "gen_ai.response.finish_reasons", "gen_ai.response.id", "gen_ai.response.model",
            "gen_ai.tool.name", "gen_ai.usage.audio_seconds",
            "gen_ai.usage.cache_creation.input_tokens", "gen_ai.usage.cache_read.input_tokens",
            "gen_ai.usage.input_audio_tokens", "gen_ai.usage.input_tokens",
            "gen_ai.usage.output_audio_tokens", "gen_ai.usage.output_image_tokens",
            "gen_ai.usage.output_tokens", "gen_ai.usage.reasoning_tokens", "grpc.status",
            "http.host", "http.method", "http.path", "http.status", "http.version",
            "inferencepool.selected_endpoint", "jwt.sub", "listener", "mcp.error.code",
            "mcp.method.name", "mcp.resource.type", "mcp.session.id", "mcp.target", "protocol",
            "reason", "retry.attempt", "route", "route_rule", "span.id", "src.addr",
            "src.identity", "tls.sni", "trace.id", "company", "agentgateway.user", "url.path",
            "url.scheme", "server.address", "server.port", "client.address", "http.request.method",
            "http.response.status_code", "network.protocol.version", "gateway",
            "gen_ai.request.max_tokens.0"]
# Span attribute keys that carry a credential, by name, in what the gateway or a client may send.
SECRET_KEYS = ["authorization", "http.request.header.authorization", "http.request.header.cookie",
               "http.response.header.set-cookie", "Cookie", "x-api-key", "api_key", "apikey", "api.key",
               "client_secret", "password", "db.password", "passwd", "access_token", "refresh_token",
               "token", "auth.token", "x-auth-token", "credentials", "proxy-authorization", "bearer",
               "accessToken", "refreshToken", "idToken", "jwt.rawToken", "sessionToken"]
# Span and resource keys removed by name: the query and the error texts, with what is flattened below
# them; only error.type stays (RE2 has no lookahead, so "below error but type" is spelled out).
SPAN_NAMED = "(?s)^((url[.]query|mcp[.]error[.]message)([.]|$)|error($|[.]($|[^t]|t($|[^y])|ty($|[^p])|typ($|[^e])|type.)))"
# Span attribute keys the gateway sets at the pinned version that must survive the guard (the token
# type is a metric label only, which this pattern never sees).
SPAN_KEYS = ["company", "jwt.sub", "agentgateway.user", "mcp.session.id", "mcp.method.name",
             "gen_ai.tool.name", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
             "gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.reasoning_tokens",
             "http.path", "url.path", "http.response.status_code",
             "client.address", "error.type", "route", "gateway"]
# Every label the gateway's metrics carry at the pinned version (its label sets, and a live scrape).
GATEWAY_LABELS = ["action", "ate_router_outcome", "ate_router_resume", "backend", "bind", "error_type",
                  "gateway", "gen_ai_operation_name", "gen_ai_request_model", "gen_ai_response_model",
                  "gen_ai_system", "gen_ai_token_type", "kind", "listener", "method", "outcome", "phase",
                  "protocol", "reason", "resource", "resource_type", "route", "route_rule", "server",
                  "status", "subtype", "tag", "transport"]
USER_LABELS = ["user", "user_id", "sub", "email", "username", "preferred_username", "name",
               "session_id", "client_id", "azp", "ip", "client_address", "groups"]


def collector():
    with open(os.path.join(TELEMETRY, "base", "collector.json"), encoding="utf-8") as f:
        return json.load(f)


def allowed():
    """The guard's pattern, as Python reads it (a plain anchored alternation reads the same in RE2)."""
    statements = collector()["processors"][GUARD]["metric_statements"]
    found = [re.fullmatch(r'keep_matching_keys\(datapoint\.attributes, "(.*)"\)', s)
             for group in statements if group["context"] == "datapoint" for s in group["statements"]]
    found = [m.group(1) for m in found if m]
    if len(found) != 1:
        raise AssertionError(f"expected one keep_matching_keys on datapoint attributes, found {len(found)}")
    return re.compile(found[0])


class CollectorTest(unittest.TestCase):
    def test_every_metrics_pipeline_is_limited_then_guarded_then_batched(self):
        pipelines = {n: p for n, p in collector()["service"]["pipelines"].items()
                     if n == "metrics" or n.startswith("metrics/")}
        # The gateway's metrics carry request labels and pass the label guard; the components'
        # own metrics have a receiver and a guard of their own, and never meet the gateway's.
        self.assertEqual({n: (p["receivers"], p["processors"]) for n, p in pipelines.items()}, {
            "metrics": (["prometheus"], ["memory_limiter", GUARD, "batch"]),
            "metrics/health": (["prometheus/health"], ["memory_limiter", HEALTH, "batch"])})

    def test_the_guard_is_exactly_these_statements(self):
        # The whole processor, so no condition, extra statement or later re-add can weaken it.
        guard = collector()["processors"][GUARD]
        datapoint = guard["metric_statements"][2]["statements"]
        self.assertEqual(guard, {"error_mode": "propagate", "metric_statements": [
            {"context": "resource", "statements": [
                'keep_matching_keys(resource.attributes, "^(service\\\\.name|service\\\\.instance\\\\.id|'
                'server\\\\.address|server\\\\.port|url\\\\.scheme)$")']},
            {"context": "scope", "statements": [
                'keep_matching_keys(scope.attributes, "^$")', 'set(scope.name, "gateway")',
                'set(scope.version, "")']},
            # A summary's points have no exemplars: setting them fails, and the guard, failing
            # closed, would drop the whole scrape, every gateway metric with it.
            {"context": "datapoint", "statements": [
                datapoint[0], "set(datapoint.exemplars, nil) where metric.type != METRIC_DATA_TYPE_SUMMARY"]}]})
        # And the allow-list itself is exactly company and the gateway's labels.
        self.assertEqual(set(allowed().pattern[2:-2].split("|")), {"company", *GATEWAY_LABELS})

    def test_no_guard_clears_exemplars_on_a_summary(self):
        # A summary's points have no exemplars, so clearing them fails; a guard failing closed then
        # drops the whole scrape. Every guard that clears them skips summaries.
        found = 0
        for name, processor in collector()["processors"].items():
            for group in processor.get("metric_statements", []):
                for statement in group["statements"]:
                    if "exemplars" in statement:
                        found += 1
                        self.assertEqual(statement, "set(datapoint.exemplars, nil) where metric.type != "
                                                    "METRIC_DATA_TYPE_SUMMARY", name)
        self.assertEqual(found, 2)

    def test_resource_attributes_are_only_the_scrape_targets(self):
        statement = collector()["processors"][GUARD]["metric_statements"][0]["statements"][0]
        # The OTTL string literal unescaped once gives the pattern the collector runs.
        pattern = re.compile(re.fullmatch(r'keep_matching_keys\(resource\.attributes, "(.*)"\)', statement)
                             .group(1).replace("\\\\", "\\"))
        for key in ("service.name", "service.instance.id", "server.address", "server.port", "url.scheme"):
            self.assertTrue(pattern.fullmatch(key), key)
        for key in ("email", "user", "service_name", "servicexname", "k8s.pod.name"):
            self.assertIsNone(pattern.fullmatch(key), key)

    def test_the_guard_fails_closed(self):
        # propagate drops the data when a statement fails, instead of sending it unguarded.
        self.assertEqual(collector()["processors"][GUARD]["error_mode"], "propagate")

    def test_the_guard_keeps_company_and_the_gateway_labels(self):
        guard = allowed()
        for label in ["company"] + GATEWAY_LABELS:
            self.assertTrue(guard.fullmatch(label), label)

    def test_the_guard_drops_every_label_that_names_a_user(self):
        guard = allowed()
        for label in USER_LABELS:
            self.assertIsNone(guard.fullmatch(label), label)
        # Anchored: a name that only contains an allowed one is dropped too.
        for label in ("company_user", "user_company", "status_email", "xstatus"):
            self.assertIsNone(guard.search(label), label)

    def test_the_guard_pattern_is_one_anchored_list_of_names(self):
        pattern = allowed().pattern
        self.assertRegex(pattern, r"^\^\([a-z_|]+\)\$$")
        names = pattern[2:-2].split("|")
        self.assertEqual(len(names), len(set(names)))

    def test_it_scrapes_only_the_gateways_metrics_port(self):
        jobs = collector()["receivers"]["prometheus"]["config"]["scrape_configs"]
        self.assertEqual([j["job_name"] for j in jobs], ["gateway"])
        # By the gateway module's headless Service: each proxy pod's address, no API access.
        self.assertEqual(jobs[0]["dns_sd_configs"],
                         [{"names": ["agentgateway-proxy-metrics.agentgateway-system.svc"], "type": "A",
                           "port": 15020, "refresh_interval": "30s"}])
        self.assertNotIn("kubernetes_sd_configs", jobs[0])
        self.assertNotIn("relabel_configs", jobs[0])

    def test_one_scrape_is_bounded_and_never_redirected(self):
        job = collector()["receivers"]["prometheus"]["config"]["scrape_configs"][0]
        self.assertIs(job["follow_redirects"], False)
        self.assertEqual((job["body_size_limit"], job["sample_limit"], job["label_limit"]), ("10MB", 50000, 32))
        # A long value (a tool's name) would fail the whole scrape; the body limit bounds it instead.
        self.assertNotIn("label_value_length_limit", job)
        self.assertEqual(job["metric_relabel_configs"],
                         [{"source_labels": ["__name__"], "regex": "agentgateway_.+", "action": "keep"}])
        batch = collector()["processors"]["batch"]
        self.assertLessEqual(batch["send_batch_size"], batch["send_batch_max_size"])

    def test_metrics_go_only_to_the_metrics_store_and_traces_only_to_the_trace_store(self):
        c = collector()
        self.assertEqual(c["service"]["pipelines"]["metrics"]["exporters"], ["otlp_http/metrics"])
        self.assertEqual(c["service"]["pipelines"]["metrics/health"]["exporters"], ["otlp_http/metrics"])
        self.assertEqual(c["service"]["pipelines"]["traces"]["exporters"], ["otlp_grpc/traces"])
        self.assertEqual(c["service"]["pipelines"]["logs"]["exporters"], ["otlp_http/logs"])
        self.assertEqual(sorted(c["service"]["pipelines"]), ["logs", "metrics", "metrics/health", "traces"])
        self.assertEqual(c["exporters"], {
            "otlp_http/metrics": {"metrics_endpoint": "http://prometheus.metrics.svc:9090/api/v1/otlp/v1/metrics"},
            "otlp_grpc/traces": {"endpoint": "tempo.traces.svc:4317", "tls": {"insecure": True},
                                 "sending_queue": BATCH},
            "otlp_http/logs": {"logs_endpoint": "http://loki.logs.svc:3100/otlp/v1/logs",
                               "sending_queue": BATCH}})

    def test_traces_and_logs_come_in_only_over_otlp_grpc_with_a_size_limit(self):
        c = collector()
        self.assertEqual(c["service"]["pipelines"]["traces"]["receivers"], ["otlp"])
        self.assertEqual(c["service"]["pipelines"]["logs"]["receivers"], ["otlp"])
        self.assertEqual(c["receivers"]["otlp"],
                         {"protocols": {"grpc": {"endpoint": "0.0.0.0:4317", "max_recv_msg_size_mib": 4}}})


class HealthTest(unittest.TestCase):
    def test_the_guard_is_exactly_these_statements(self):
        # Target-only resource attributes, no exemplars, and only checked label keys.
        self.assertEqual(collector()["processors"][HEALTH], {"error_mode": "propagate", "metric_statements": [
            {"context": "resource", "statements": [
                'keep_matching_keys(resource.attributes, "^(service\\\\.name|service\\\\.instance\\\\.id|'
                'server\\\\.address|server\\\\.port|url\\\\.scheme)$")']},
            {"context": "scope", "statements": [
                'keep_matching_keys(scope.attributes, "^$")', 'set(scope.name, "health")', 'set(scope.version, "")']},
            # Only the label keys the acceptance check has checked, per job: the identity and ratelimit
            # jobs have their own, every other job the shared list. A summary's points have no exemplars:
            # setting them fails, and the guard, failing closed, would drop the scrape.
            {"context": "datapoint", "statements": [
                'keep_matching_keys(datapoint.attributes, "^(' + "|".join(HEALTH_CHECK.LABELS) + ')$") where '
                'resource.attributes["service.name"] != "identity" and resource.attributes["service.name"] != '
                '"identity-database" and resource.attributes["service.name"] != "ratelimit"',
                'keep_matching_keys(datapoint.attributes, "^(' + "|".join(HEALTH_CHECK.JOB_LABELS["identity"])
                + ')$") where resource.attributes["service.name"] == "identity"',
                'keep_matching_keys(datapoint.attributes, "^(' + "|".join(HEALTH_CHECK.JOB_LABELS["identity-database"])
                + ')$") where resource.attributes["service.name"] == "identity-database"',
                'keep_matching_keys(datapoint.attributes, "^(' + "|".join(HEALTH_CHECK.JOB_LABELS["ratelimit"])
                + ')$") where resource.attributes["service.name"] == "ratelimit"',
                "set(datapoint.exemplars, nil) where metric.type != METRIC_DATA_TYPE_SUMMARY"]}]})
        for keys in (HEALTH_CHECK.LABELS, *HEALTH_CHECK.JOB_LABELS.values()):
            self.assertRegex("|".join(keys), r"^[a-z_|]+$")
        self.assertEqual(set(HEALTH_CHECK.JOB_LABELS), {"identity", "identity-database", "ratelimit"})

    def test_each_job_keeps_only_its_components_metrics_and_is_bounded(self):
        jobs = collector()["receivers"]["prometheus/health"]["config"]["scrape_configs"]
        self.assertEqual([j["job_name"] for j in jobs], list(HEALTH_CHECK.JOBS))
        for j in jobs:
            with self.subTest(job=j["job_name"]):
                # Exactly the families the acceptance check lists, written out: no prefix that
                # would take a new metric (with new labels) in unseen.
                self.assertEqual(j["metric_relabel_configs"], [
                    {"source_labels": ["__name__"], "action": "keep",
                     "regex": "(" + "|".join(HEALTH_CHECK.FAMILIES[j["job_name"]]) + ")" + HEALTH_CHECK.SUFFIXES}])
                for name in HEALTH_CHECK.FAMILIES[j["job_name"]]:
                    self.assertRegex(name, r"^[a-z_]+$")
                self.assertIs(j["follow_redirects"], False)
                self.assertEqual((j["scrape_interval"], j["body_size_limit"], j["sample_limit"], j["label_limit"]),
                                 ("30s", "10MB", 20000, 32))
                self.assertNotIn("relabel_configs", j)
                self.assertNotIn("honor_labels", j)

    def test_the_allow_lists_take_health_metrics_and_nothing_with_request_data(self):
        keep = {job: HEALTH_CHECK.family(job) for job in HEALTH_CHECK.JOBS}
        wanted = {"collector": ["otelcol_exporter_send_failed_metric_points", "otelcol_exporter_queue_size",
                                "otelcol_receiver_refused_spans", "otelcol_processor_memory_limiter_refused_spans",
                                "otelcol_process_uptime", "otelcol_process_memory_rss"],
                  "metrics-store": ["prometheus_ready", "prometheus_tsdb_storage_blocks_bytes",
                                    "prometheus_tsdb_compactions_failed_total", "prometheus_config_last_reload_successful",
                                    "process_resident_memory_bytes"],
                  "log-store": ["loki_ingester_wal_disk_usage_percent", "loki_discarded_samples_total",
                                "loki_ingester_chunks_flush_failures_total", "loki_build_info"],
                  "trace-store": ["tempo_live_store_ready", "tempo_live_store_local_failed_flushes_total",
                                  "tempo_live_store_complete_queue_length", "tempodb_retention_errors_total",
                                  "tempo_discarded_spans_total"]}
        # Request routes and paths, query texts, the runtime's own detail, and the gateway's
        # company-labelled metrics, which pass only through the gateway's guard.
        unwanted = ["agentgateway_requests_total", "tempo_request_duration_seconds", "loki_request_duration_seconds",
                    "loki_distributor_lag_ms_total", "loki_ingester_client_request_duration_seconds_bucket",
                    "prometheus_http_requests_total", "loki_query_frontend_queries_total", "go_gc_duration_seconds",
                    "tempo_query_frontend_queries_total", "up"]
        for job, names in wanted.items():
            for name in names:
                self.assertTrue(keep[job].fullmatch(name), (job, name))
        for job, pattern in keep.items():
            for name in unwanted:
                self.assertIsNone(pattern.fullmatch(name), (job, name))

    def test_the_collector_reads_its_own_metrics_only_on_loopback(self):
        c = collector()
        self.assertEqual(c["service"]["telemetry"], {"metrics": {"level": "normal", "readers": [
            {"pull": {"exporter": {"prometheus": {"host": "127.0.0.1", "port": 8888}}}}]}})
        job = c["receivers"]["prometheus/health"]["config"]["scrape_configs"][0]
        self.assertEqual(job["static_configs"], [{"targets": ["127.0.0.1:8888"]}])


class TraceGuardTest(unittest.TestCase):
    def test_every_traces_pipeline_is_limited_then_guarded_and_batched_by_its_exporter(self):
        pipelines = {n: p for n, p in collector()["service"]["pipelines"].items()
                     if n == "traces" or n.startswith("traces/")}
        self.assertTrue(pipelines)
        for name, p in pipelines.items():
            self.assertEqual(p["processors"], ["memory_limiter", SECRETS], name)
            for exporter in p["exporters"]:
                self.assertEqual(collector()["exporters"][exporter]["sending_queue"], BATCH, name)

    def test_the_guard_is_exactly_these_statements(self):
        # The whole processor, so no condition, extra statement or later re-add can weaken it.
        guard = collector()["processors"][SECRETS]
        self.assertEqual(sorted(guard), ["error_mode", "log_statements", "trace_statements"])
        self.assertEqual({"error_mode": guard["error_mode"], "trace_statements": guard["trace_statements"]},
                         {"error_mode": "propagate", "trace_statements": [
            {"context": "resource", "statements": [
                'flatten(resource.attributes)',
                f'delete_matching_keys(resource.attributes, "{SPAN_NAMED}")',
                f'delete_matching_keys(resource.attributes, "{CRED}")',
                f'replace_all_patterns(resource.attributes, "value", "{JWT}", "[redacted]")']},
            {"context": "scope", "statements": [
                'keep_matching_keys(scope.attributes, "^$")', 'set(scope.name, "gateway")',
                'set(scope.version, "")']},
            {"context": "span", "statements": [
                # Nested maps and lists become top-level keys first, so the key and value rules reach them.
                'flatten(span.attributes)',
                # The query and the error texts with whatever is below them; error.type stays.
                f'delete_matching_keys(span.attributes, "{SPAN_NAMED}")',
                f'delete_matching_keys(span.attributes, "{CRED}")',
                'replace_pattern(span.attributes["url.path"], "(?s)[?].*", "")',
                'replace_pattern(span.attributes["http.path"], "(?s)[?].*", "")',
                'replace_pattern(span.attributes["url.full"], "(?s)[?].*", "")',
                'replace_pattern(span.attributes["mcp.resource.uri"], "(?s)[?].*", "")',
                'replace_pattern(span.name, "(?s)[?].*", "")',
                f'replace_all_patterns(span.attributes, "value", "{JWT}", "[redacted]")',
                # The status text is the request's error, which can quote a refused resource.
                'set(span.status.message, "")']},
            {"context": "spanevent", "statements": [
                'flatten(spanevent.attributes)',
                f'delete_matching_keys(spanevent.attributes, "{CRED}")',
                f'replace_all_patterns(spanevent.attributes, "value", "{JWT}", "[redacted]")']}]})

    def test_the_span_key_rules_reach_flattened_keys_and_keep_the_gateways(self):
        named, cred = re.compile(SPAN_NAMED), re.compile(CRED)
        for key in ("url.query", "url.query.0", "error", "error.", "error.1", "error.message", "error.0.message",
                    "error.t", "error.ty", "error.typ", "error.types", "error.type.0", "error.type.message", "error.type\nx",
                    "mcp.error.message", "mcp.error.message.0"):
            self.assertTrue(named.search(key), key)
        for key in ("token.0", "x.session_token.1", "headers.authorization", "api_key.0"):
            self.assertTrue(cred.search(key), key)
        for key in ("errors", "error_type", "mcp.error.code"):
            self.assertIsNone(named.search(key), key)
        for key in SPAN_KEYS:
            self.assertIsNone(named.search(key), key)
            self.assertIsNone(cred.search(key), key)


class LogGuardTest(unittest.TestCase):
    def test_every_logs_pipeline_is_limited_then_guarded_and_batched_by_its_exporter(self):
        c = collector()
        pipelines = {n: p for n, p in c["service"]["pipelines"].items() if n == "logs" or n.startswith("logs/")}
        self.assertTrue(pipelines)
        for name, p in pipelines.items():
            self.assertEqual(p["processors"], ["memory_limiter", SECRETS], name)
            for exporter in p["exporters"]:
                self.assertEqual(c["exporters"][exporter]["sending_queue"], BATCH, name)

    def test_the_guard_is_exactly_these_statements(self):
        self.assertEqual(collector()["processors"][SECRETS]["log_statements"], [
            {"context": "resource", "statements": [
                # Nested maps and lists become top-level keys first, so the key and value rules reach them.
                'flatten(resource.attributes)',
                'delete_matching_keys(resource.attributes, "^url[.]query([.]|$)")',
                f'delete_matching_keys(resource.attributes, "{CRED}")',
                f'replace_all_patterns(resource.attributes, "value", "{JWT}", "[redacted]")']},
            {"context": "scope", "statements": [
                'keep_matching_keys(scope.attributes, "^$")', 'set(scope.name, "gateway")',
                'set(scope.version, "")']},
            {"context": "log", "statements": [
                'flatten(log.attributes)',
                # The query and the error texts, with whatever was flattened below them.
                'delete_matching_keys(log.attributes, "^(url[.]query|mcp[.]error[.]message|error)([.]|$)")',
                f'delete_matching_keys(log.attributes, "{CRED}")',
                'replace_pattern(log.attributes["url.path"], "(?s)[?].*", "")',
                'replace_pattern(log.attributes["http.path"], "(?s)[?].*", "")',
                'replace_pattern(log.attributes["url.full"], "(?s)[?].*", "")',
                'replace_pattern(log.attributes["mcp.resource.uri"], "(?s)[?].*", "")',
                f'replace_all_patterns(log.attributes, "value", "{JWT}", "[redacted]")',
                # Only a text body is kept; the patterns run on text only, where they cannot fail.
                'set(log.body, "") where log.body != nil and not IsString(log.body)',
                'replace_pattern(log.body, "[?][^ ]*", "") where IsString(log.body)',
                f'replace_pattern(log.body, "{JWT}", "[redacted]") where IsString(log.body)']}])

    def test_the_key_rules_reach_flattened_keys(self):
        groups = collector()["processors"][SECRETS]["log_statements"]
        cred = re.compile(CRED)
        named = re.compile(re.search(r'"(\^\(url.*?)"', groups[2]["statements"][1]).group(1))
        for key in ("token.0", "x.session_token.1", "headers.authorization", "refreshToken", "token",
                    "http.request.header.cookie.0", "api_key.0"):
            self.assertTrue(cred.search(key), key)
        for key in ("url.query", "url.query.0", "error", "error.1", "mcp.error.message", "mcp.error.message.0"):
            self.assertTrue(named.search(key), key)
        for key in LOG_KEYS:
            self.assertIsNone(cred.search(key), key)
            self.assertIsNone(named.search(key), key)

    def test_the_body_loses_its_query_and_tokens(self):
        statements = collector()["processors"][SECRETS]["log_statements"][2]["statements"]
        query = re.search(r'replace_pattern\(log\.body, "(.*?)", ""\)', statements[-2]).group(1)
        token = re.search(r'replace_pattern\(log\.body, "(.*?)", "\[redacted\]"\)', statements[-1]).group(1)
        line = re.sub(query, "", "GET /mcp?api_key=x&b=2 200")
        self.assertEqual(line, "GET /mcp 200")
        self.assertEqual(re.sub(token, "[redacted]", "GET /a 401 eyJa.eyJb.c"), "GET /a 401 [redacted]")

    def test_the_patterns_need_no_escapes(self):
        # OTTL reads string literals with Go escapes, where "\." is invalid; the collector refused it.
        self.assertNotIn("\\", CRED + JWT)

    def test_credential_keys_are_removed(self):
        for key in SECRET_KEYS:
            self.assertTrue(re.search(CRED, key), key)

    def test_the_gateways_own_keys_stay(self):
        # Token counts end in "tokens" and stay; a key ending in "token", in any case, goes.
        for key in SPAN_KEYS:
            self.assertIsNone(re.search(CRED, key), key)

    def test_token_like_values_are_redacted(self):
        jwt = re.compile(JWT)
        self.assertTrue(jwt.search("Bearer eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJhIn0.c2ln"))
        self.assertTrue(jwt.search("token=eyJhbGciOiJub25lIn0.eyJzdWIiOiJhIn0."))
        for value in ("/mcp", "alice", "acme", "tools/call", "eyJ", "eyJabc"):
            self.assertIsNone(jwt.search(value), value)

    def test_the_query_is_cut_from_paths_and_names(self):
        # Dot-all: a decoded URI may hold a newline, which "." alone does not match in RE2 or here.
        cut = re.compile("(?s)[?].*")
        self.assertEqual(cut.sub("", "/mcp?access_token=x&y=1"), "/mcp")
        self.assertEqual(cut.sub("", "GET /mcp?api_key=x"), "GET /mcp")
        self.assertEqual(cut.sub("", "/mcp"), "/mcp")
        self.assertEqual(cut.sub("", "file:///r?x=1\napi_key=secret"), "file:///r")
        self.assertEqual(cut.sub("", "/mcp?a=1\r\nb=2"), "/mcp")


def gateway_policy():
    with open(os.path.join(TELEMETRY, "base", "gateway-telemetry.yaml"), encoding="utf-8") as f:
        return f.read()


class GatewayPolicyTest(unittest.TestCase):
    def test_the_gateway_adds_only_the_company(self):
        self.assertEqual(re.findall(r"- name: (\S+)\n\s+expression: (.+)", gateway_policy()),
                         [("company", "jwt.company"), ("company", 'coalesce(jwt.company, "unknown")'),
                          ("company", 'coalesce(jwt.company, "unknown")')])

    def test_the_access_log_drops_the_query_and_goes_to_the_collector(self):
        text = gateway_policy()
        start = text.index("    accessLog:")
        log = text[start:text.index("\n---", start)]
        self.assertIn("preset: Otel", log)
        # Removed from the shared fields, so neither the console nor the export keeps it; the export
        # sets no fields of its own that could bring it back.
        self.assertRegex(log, r"      attributes:\n        remove:\n          - url.query\n"
                              r"          - mcp.resource.uri\n          - mcp.error.message\n          - error\n        add:")
        otlp = log[log.index("      otlp:"):]
        self.assertNotIn("attributes", otlp)
        self.assertRegex(otlp, r"backendRef:\n\s+kind: Service\n\s+name: otel-collector\n\s+namespace: telemetry\n\s+port: 4317\n")
        self.assertIn("protocol: GRPC", otlp)
        self.assertNotIn("filter", log)

    def test_traces_go_to_the_collector_over_grpc_and_a_tenth_are_sampled(self):
        full = gateway_policy()
        # The tracing block alone: the access log's export names the same Service.
        start = full.index("    tracing:")
        text = full[start:full.index("\n---", start)]
        self.assertRegex(text, r"backendRef:\n\s+kind: Service\n\s+name: otel-collector\n\s+namespace: telemetry\n\s+port: 4317\n")
        self.assertIn("protocol: GRPC", text)
        self.assertIn('randomSampling: "0.1"', text)
        # The caller's choice is followed: no override of client sampling or of an unsampled parent.
        self.assertNotIn("clientSampling", text)
        self.assertNotIn("parentNotSampled", text)


def containers(doc):
    """Each container of a rendered pod template, as its text."""
    section = re.split(r"(?m)^      (?=\w)", doc.split("\n      containers:\n", 1)[1], maxsplit=1)[0]
    return re.split(r"(?m)^      - ", section)[1:]


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        out = {}
        for name, module in (("telemetry", TELEMETRY), ("metrics", METRICS), ("traces", TRACES), ("logs", LOGS),
                             ("gateway", os.path.join(ROOT, "modules", "gateway")),
                             ("ratelimit", os.path.join(ROOT, "modules", "ratelimit")),
                             ("access", os.path.join(ROOT, "modules", "access"))):
            r = subprocess.run(["kubectl", "kustomize", os.path.join(module, "profiles", "local")],
                               capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                raise AssertionError(f"kubectl kustomize {name}: {r.stderr}")
            out[name] = r.stdout.split("\n---\n")
        cls.docs = out

    def one(self, module, kind, name):
        found = [d for d in self.docs[module] if re.search(rf"^kind: {kind}$", d, re.M)
                 and re.search(rf"^  name: {re.escape(name)}(-[a-z0-9]{{10}})?$", d, re.M)]
        self.assertEqual(len(found), 1, (module, kind, name))
        return found[0]

    def test_each_health_job_finds_its_stores_service_and_may_reach_it(self):
        jobs = {j["job_name"]: j for j in collector()["receivers"]["prometheus/health"]["config"]["scrape_configs"]}
        for job, service in HEALTH_SERVICES.items():
            if service is None:
                continue
            namespace, name, port = service
            workload = "access" if namespace == "access" else name
            with self.subTest(job=job):
                # By DNS name only: no role to list anything, and no target where the module is absent.
                self.assertEqual(jobs[job]["dns_sd_configs"],
                                 [{"names": [f"{name}.{namespace}.svc"], "type": "A", "port": port, "refresh_interval": "30s"}])
                self.assertNotIn("kubernetes_sd_configs", jobs[job])
                svc = self.one(namespace, "Service", name)
                self.assertIn(f"\n  namespace: {namespace}\n", svc)
                self.assertRegex(svc, rf"\n  - name: \S+\n    port: {port}\n")
                policy = self.one(namespace, "NetworkPolicy", workload)
                self.assertRegex(policy, r"kubernetes.io/metadata.name: telemetry\n\s+podSelector:\n\s+matchLabels:\n\s+app: otel-collector")
                self.assertIn(f"port: {port}\n", policy)

    def test_the_trace_stores_health_port_is_its_internal_listener(self):
        # Metrics, readiness and profiles only: the query API stays on 3200, which no pod may reach.
        config = self.one("traces", "ConfigMap", "tempo-config")
        self.assertRegex(config, r"\n    internal_server:\n      enable: true\n      http_listen_address: 0.0.0.0\n"
                                 r"      http_listen_port: 3101\n      register_instrumentation: true\n")
        self.assertRegex(self.one("traces", "StatefulSet", "tempo"), r"- containerPort: 3101\n\s+name: metrics\n")
        self.assertRegex(self.one("traces", "Service", "tempo"), r"- name: metrics\n    port: 3101\n    targetPort: metrics\n")

    def test_the_collector_runs_the_file_the_tests_read(self):
        doc = self.one("telemetry", "ConfigMap", "otel-collector-config")
        self.assertIn("collector.yaml: |", doc)
        self.assertIn('"' + GUARD + '"', doc)
        hashed = re.search(r"^  name: (otel-collector-config-[a-z0-9]{10})$", doc, re.M).group(1)
        self.assertIn(f"name: {hashed}", self.one("telemetry", "Deployment", "otel-collector"))

    def test_the_collector_has_no_access_to_the_kubernetes_api(self):
        roles = [d for d in self.docs["telemetry"] if re.search(r"^kind: (Cluster)?Role(Binding)?$", d, re.M)]
        # Only the isolated node reader has RBAC. Its precise scope is checked in identity_volume_test.
        self.assertEqual(len(roles), 2)
        for role in roles:
            self.assertIn("  name: platform-identity-volume", role)
            self.assertNotIn("otel-collector", role)
        self.assertIn("\n      automountServiceAccountToken: false\n", self.one("telemetry", "Deployment", "otel-collector"))

    def test_the_replica_alert_counts_the_gateway_s_replicas(self):
        """The rule copies the gateway module's replica count: a change to one must change the rule too."""
        params = self.one("gateway", "AgentgatewayParameters", "agentgateway-proxy")
        self.assertIn("\n  deployment:\n    spec:\n      replicas: 2\n", params)
        with open(os.path.join(TELEMETRY, "base", "rules.json"), encoding="utf-8") as f:
            rules = {r["alert"]: r for g in json.load(f)["groups"] for r in g["rules"] if "alert" in r}
        rule = rules["GatewayReplicasMissing"]
        self.assertEqual(rule["expr"], '(count(up{job="gateway"} == 1) or vector(0)) < 2'
                                       ' unless on () absent(up{job="collector"})')
        self.assertIn("Fewer than 2 gateway replicas", rule["annotations"]["description"])

    def test_the_unreached_count_alert_reads_what_the_gateway_and_the_service_report(self):
        """The rule compares the gateway's calls with the service's answers, and names the objects that
        let the gateway reach the service: each must still be there."""
        with open(os.path.join(TELEMETRY, "base", "rules.json"), encoding="utf-8") as f:
            rules = {r["alert"]: r for g in json.load(f)["groups"] for r in g["rules"] if "alert" in r}
        rule = rules["RateLimitUnreachable"]
        answers = 'ratelimit_service_response_time_seconds_count{job="ratelimit",grpc_method="ShouldRateLimit"}'
        self.assertEqual(rule["expr"],
                         'sum(increase(agentgateway_request_duration_seconds_bucket'
                         '{job="gateway",route!="unknown",reason!~"JwtAuth|DirectResponse|Overload|RateLimit",le="10"}[10m])) >= 10'
                         f' and on () ((sum(increase({answers}[11m])) or vector(0))'
                         f' + (sum(last_over_time({answers}[11m]) unless {answers} offset 11m) or vector(0))) == 0'
                         ' and on () count(up{job="ratelimit"} == 1) > 0 unless on () absent(up{job="collector"})')
        # A bound of the gateway's duration histogram.
        self.assertIn(10.0, GATEWAY_BOUNDS)
        # The collector keeps the service's answers and, for the ratelimit job, their method.
        self.assertIn("ratelimit_service_response_time_seconds", HEALTH_CHECK.FAMILIES["ratelimit"])
        self.assertIn('keep_matching_keys(datapoint.attributes, "^(grpc_method|pool)$") '
                      'where resource.attributes["service.name"] == "ratelimit"', json.dumps(collector()).replace('\\"', '"'))
        # The whole Gateway asks the ratelimit Service's gRPC port and lets a call through when it cannot.
        policy = self.one("gateway", "AgentgatewayPolicy", "mcp-limits")
        self.assertIn("\n  targetRefs:\n  - group: gateway.networking.k8s.io\n    kind: Gateway\n"
                      "    name: agentgateway-proxy\n", policy)
        self.assertRegex(policy, r"\n      global:\n        backendRef:\n          kind: Service\n"
                                 r"          name: ratelimit\n          namespace: ratelimit\n          port: 8081\n")
        self.assertIn("\n        failureMode: FailOpen\n", policy)
        description = rule["annotations"]["description"]
        for kind, name in (("ReferenceGrant", "agentgateway-ratelimit"), ("NetworkPolicy", "ratelimit")):
            self.one("ratelimit", kind, name)
            self.assertIn(f"`{name}`", description)
        self.assertIn("`mcp-limits`", description)

    def test_the_gateway_names_its_proxy_pods_for_the_collector(self):
        svc = self.one("gateway", "Service", "agentgateway-proxy-metrics")
        self.assertIn("\n  namespace: agentgateway-system\n", svc)
        self.assertIn("\n  clusterIP: None\n", svc)
        # A replica that is not ready stays a target, so GatewayDown sees its up fall to 0.
        self.assertIn("\n  publishNotReadyAddresses: true\n", svc)
        self.assertRegex(svc, r"\n  selector:\n    gateway.networking.k8s.io/gateway-name: agentgateway-proxy(\n|$)")
        self.assertEqual(svc.count("\n    gateway.networking.k8s.io/gateway-name:"), 1)
        self.assertIn("\n  ports:\n  - name: metrics\n    port: 15020\n    targetPort: 15020\n", svc)
        self.assertEqual(re.findall(r"\n    port: (\d+)", svc), ["15020"])
        # The gateway's own policy admits the collector on that port.
        policy = self.one("gateway", "NetworkPolicy", "agentgateway-proxy")
        self.assertRegex(policy, r"app: otel-collector\n    ports:\n    - port: 15020\n")

    def test_only_the_gateways_pods_reach_the_collector_and_only_to_send_traces(self):
        doc = self.one("telemetry", "NetworkPolicy", "otel-collector")
        self.assertEqual(doc.count("- from:"), 1)
        ingress = doc[doc.index("\n  ingress:\n"):doc.index("\n  podSelector:\n")]
        self.assertRegex(ingress, r"kubernetes.io/metadata.name: agentgateway-system\n\s+podSelector:\n\s+matchLabels:\n"
                                  r"\s+gateway.networking.k8s.io/gateway-name: agentgateway-proxy")
        self.assertEqual(re.findall(r"port: (\d+)", ingress), ["4317"])
        self.assertNotIn("ipBlock", doc)

    def test_the_collectors_service_offers_only_otlp(self):
        doc = self.one("telemetry", "Service", "otel-collector")
        self.assertEqual(re.findall(r"port: (\d+)", doc), ["4317"])

    def test_local_traces_every_call(self):
        doc = self.one("telemetry", "AgentgatewayPolicy", "telemetry")
        self.assertIn('randomSampling: "true"', doc)
        # A caller's trace context marked not sampled would otherwise keep a test call out.
        self.assertIn('parentNotSampled: "true"', doc)

    def test_each_network_policy_selects_its_workload(self):
        # A policy whose selector matches no pod isolates nothing, and the rule tests above would pass.
        for module, policy, kind, workload in (
                ("telemetry", "otel-collector", "Deployment", "otel-collector"),
                ("traces", "tempo", "StatefulSet", "tempo"),
                ("logs", "loki", "StatefulSet", "loki"),
                ("metrics", "prometheus", "StatefulSet", "prometheus")):
            doc = self.one(module, "NetworkPolicy", policy)
            ns = re.search(r"^  namespace: (\S+)$", doc, re.M).group(1)
            self.assertEqual(ns, re.search(r"^  namespace: (\S+)$", self.one(module, kind, workload), re.M).group(1),
                             (module, policy))
            selected = re.search(r"^spec:\n(?:.*\n)*?  podSelector:\n    matchLabels:\n((?:      .+\n)+)", doc, re.M).group(1)
            self.assertIn("policyTypes:\n  - Ingress", doc)
            labels = self.one(module, kind, workload)
            template = labels[labels.index("  template:"):]
            template = re.search(r"    metadata:\n      labels:\n((?:        .+\n)+)", template).group(1)
            self.assertEqual(sorted(l.strip() for l in selected.splitlines()),
                             sorted(l.strip() for l in template.splitlines()), (module, policy))

    def test_the_grant_covers_only_the_collectors_service(self):
        doc = self.one("telemetry", "ReferenceGrant", "gateway-telemetry")
        self.assertIn("namespace: telemetry", doc)
        self.assertRegex(doc, r"from:\n\s+- group: agentgateway.dev\n\s+kind: AgentgatewayPolicy\n\s+namespace: agentgateway-system")
        self.assertRegex(doc, r"to:\n\s+- group: \"\"\n\s+kind: Service\n\s+name: otel-collector\n?$")

    def test_only_the_collector_and_grafana_reach_the_trace_store_each_on_its_ports(self):
        # The whole spec, so no added rule (an empty one admits everyone) or extra port gets through:
        # the collector sends spans in on 4317 and reads on 3101 the store's own metrics and on 9100
        # its volume's, never the query API (3200), which only the dashboards module's Grafana reads.
        doc = self.one("traces", "NetworkPolicy", "tempo")
        self.assertEqual(doc[doc.index("spec:"):].rstrip(), """spec:
  egress: []
  ingress:
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: telemetry
      podSelector:
        matchLabels:
          app: otel-collector
    ports:
    - port: 4317
      protocol: TCP
    - port: 3101
      protocol: TCP
    - port: 9100
      protocol: TCP
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: dashboards
      podSelector:
        matchLabels:
          app: grafana
    ports:
    - port: 3200
      protocol: TCP
  podSelector:
    matchLabels:
      app: tempo
  policyTypes:
  - Ingress
  - Egress""")

    def test_only_the_collector_and_grafana_reach_the_log_store(self):
        # The whole spec, so no added rule (an empty one admits everyone) or extra port gets through:
        # the collector on Loki's own port, Grafana on the read-only query port.
        doc = self.one("logs", "NetworkPolicy", "loki")
        self.assertEqual(doc[doc.index("spec:"):].rstrip(), """spec:
  egress: []
  ingress:
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: telemetry
      podSelector:
        matchLabels:
          app: otel-collector
    ports:
    - port: 3100
      protocol: TCP
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: dashboards
      podSelector:
        matchLabels:
          app: grafana
    ports:
    - port: 3102
      protocol: TCP
  podSelector:
    matchLabels:
      app: loki
  policyTypes:
  - Ingress
  - Egress""")

    @staticmethod
    def block(doc, key, indent):
        """The lines of a rendered key's block: the key and everything indented below it."""
        lines = doc[re.search(rf"\n {{{indent}}}{key}:( |\n)", doc).start() + 1:].split("\n")
        below = itertools.takewhile(lambda l: l.startswith(" " * (indent + 2)) or l.startswith(" " * indent + "- "), lines[1:])
        return "\n".join([lines[0], *below])

    def access_logs(self, docs):
        """Each rendered policy with an access log: (namespace/name, its targets, its access log block)."""
        out = []
        for doc in docs:
            # Only spec.frontend.accessLog, with any value: the gateway reads `accessLog: {}` as its
            # default log.
            if not re.search(r"^kind: AgentgatewayPolicy$", doc, re.M) or not re.search(r"^  frontend:", doc, re.M):
                continue
            frontend = self.block(doc, "frontend", 2)
            if not re.search(r"^    accessLog:", frontend, re.M):
                continue
            meta = self.block(doc, "metadata", 0)
            name = re.search(r"^  namespace: (\S+)$", meta, re.M).group(1) + "/" + re.search(r"^  name: (\S+)$", meta, re.M).group(1)
            out.append((name, self.block(doc, "targetRefs", 2), self.block("\n" + frontend, "accessLog", 4)))
        return out

    def listeners(self):
        """The names of the rendered Gateway's listeners, from its own list."""
        listeners = self.block(self.one("gateway", "Gateway", "agentgateway-proxy"), "listeners", 2)
        names = []
        for item in re.split(r"\n  - ", "\n" + listeners.split("\n", 1)[1])[1:]:
            first, *rest = item.split("\n")
            keys = [first] + [line[4:] for line in rest if line.startswith("    ") and not line.startswith("     ")]
            names += [key[len("name: "):] for key in keys if key.startswith("name: ")]
        return names

    def fields(self, block):
        """An access log block without its export."""
        lines, skip = [], False
        for line in block.split("\n"):
            if line.startswith("      ") and not line.startswith("       "):
                skip = line == "      otlp:"
            if not skip:
                lines.append(line)
        return "\n".join(lines)

    def test_the_gateway_alone_logs_without_the_query(self):
        # Without the telemetry module, its one access log covers the whole Gateway, on the console.
        (name, refs, block), = self.access_logs(self.docs["gateway"])
        self.assertEqual(name, "agentgateway-system/access-log")
        self.assertEqual(refs, "  targetRefs:\n  - group: gateway.networking.k8s.io\n    kind: Gateway\n"
                               "    name: agentgateway-proxy")
        self.assertEqual(block, "    accessLog:\n      attributes:\n        add:\n"
                                '        - expression: coalesce(jwt.company, "unknown")\n          name: company\n'
                                "        remove:\n        - url.query\n        - mcp.resource.uri\n"
                                "        - mcp.error.message\n        - error\n      preset: Otel")

    def test_with_telemetry_each_listener_logs_the_same_fields_and_exports_them(self):
        # The telemetry module's replaces the gateway module's on a listener, never on the whole
        # Gateway, where two would compete; every listener has one, so no request skips the export.
        (_, _, gateway), = self.access_logs(self.docs["gateway"])
        self.assertIn("\n  namespace: agentgateway-system\n", self.one("gateway", "Gateway", "agentgateway-proxy"))
        listeners = self.listeners()
        self.assertEqual(listeners, ["http"])
        found = self.access_logs(self.docs["telemetry"])
        sections = []
        for name, refs, block in found:
            with self.subTest(name=name):
                self.assertTrue(name.startswith("agentgateway-system/"), name)  # the Gateway's namespace
                section = re.fullmatch(re.escape("  targetRefs:\n  - group: gateway.networking.k8s.io\n    kind: Gateway\n"
                                                 "    name: agentgateway-proxy\n    sectionName: ") + r"(\S+)", refs)
                self.assertTrue(section, refs)
                sections.append(section.group(1))
                self.assertEqual(self.fields(block), gateway)
                # Exactly the export: fields of its own (attributes, filter) would replace the console's.
                otlp = self.block("\n" + block, "otlp", 6)
                self.assertEqual(otlp, "      otlp:\n        backendRef:\n          kind: Service\n          name: otel-collector\n"
                                       "          namespace: telemetry\n          port: 4317\n        protocol: GRPC")
        self.assertEqual(sorted(sections), sorted(listeners))  # one per listener, none twice

    def test_no_other_module_renders_an_access_log(self):
        # Any other access log, from a file or a patch, would compete with these two. Each profile
        # of the gateway module has its one, each of the telemetry module its own, others none.
        expected = {"gateway": ["agentgateway-system/access-log"],
                    "telemetry": ["agentgateway-system/telemetry-access-log"]}
        for module in sorted(os.listdir(os.path.join(ROOT, "modules"))):
            for profile in sorted(os.listdir(os.path.join(ROOT, "modules", module, "profiles"))):
                with self.subTest(module=module, profile=profile):
                    r = subprocess.run(["kubectl", "kustomize", os.path.join(ROOT, "modules", module, "profiles", profile)],
                                       capture_output=True, text=True, timeout=120)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    found = [name for name, _, _ in self.access_logs(r.stdout.split("\n---\n"))]
                    self.assertEqual(found, expected.get(module, []))

    def local_limit(self):
        sts = self.one("logs", "StatefulSet", "loki")
        rate = float(re.search(r"- -distributor.ingestion-rate-limit-mb=([0-9.]+)\n", sts).group(1))
        burst = float(re.search(r"- -distributor.ingestion-burst-size-mb=([0-9.]+)\n", sts).group(1))
        return sts, rate * 2**20, burst * 2**20

    def test_the_local_log_store_takes_in_at_most_its_volume(self):
        # k3d's storage does not hold the claim's size, so the intake limit is the bound: every line
        # it takes in, uncompressed, for the retention plus the time lines wait in the WAL before
        # they are written and past retention before they are deleted, within four fifths of the
        # volume (the rest for the index and caches).
        sts, rate, burst = self.local_limit()
        config = self.one("logs", "ConfigMap", "loki-config")
        hours = lambda key: int(re.search(rf"\n +{key}: (\d+)h\n", config).group(1))
        held = hours("retention_period") + hours("max_chunk_age") + hours("retention_delete_delay")
        self.assertEqual(held, 168 + 2 + 2)
        volume = int(re.search(r"storage: (\d+)Gi", sts).group(1)) * 2**30
        self.assertLessEqual(rate * held * 3600 + burst, 0.8 * volume)

    def test_a_logs_batch_fits_the_local_burst(self):
        # A batch larger than the burst is refused however long it waits, and then lost. Batches are
        # counted in encoded bytes, which are never fewer than the bytes the store charges for them,
        # since a client decides how long a line's path is.
        _, _, burst = self.local_limit()
        batch = collector()["exporters"]["otlp_http/logs"]["sending_queue"]["batch"]
        self.assertEqual(batch["sizer"], "bytes")
        self.assertLessEqual(batch["min_size"], batch["max_size"])
        self.assertLessEqual(batch["max_size"], burst)

    def trace_limit(self):
        sts = self.one("traces", "StatefulSet", "tempo")
        arg = lambda name: int(re.search(rf"- -{re.escape(name)}=([0-9]+)\n", sts).group(1))
        return (sts, arg("distributor.ingestion-rate-limit-bytes"), arg("distributor.ingestion-burst-size-bytes"),
                arg("backend-scheduler.provider.work.max-compaction-level"))

    def tempo_settings(self):
        """The store's configuration file from the rendered ConfigMap, by dotted path."""
        rendered = self.one("traces", "ConfigMap", "tempo-config").split("tempo.yaml: |\n", 1)[1]
        lines = []
        for line in rendered.splitlines():
            if line.strip() and not line.startswith("    "):
                break
            lines.append(line)
        return STORE.settings("\n".join(lines))

    def test_the_local_trace_store_takes_in_at_most_its_volume(self):
        # k3d's storage does not hold the claim's size, so the intake limit is the bound. Every byte
        # taken in is held at most 1.25 times over on disk (measured: 0.34 for the gateway's smallest
        # spans, 1.02 for incompressible ones):
        # twice in the live store (its write-ahead log and the completed block) until it deletes the
        # block's files, and in storage once plus once per compaction level it may pass through,
        # until retention deletes it. Bursts count once per copy. Each block also costs a fixed
        # amount (a bloom filter shard, 100 KiB at the pinned version, and five small files): one
        # block per max_block_duration in the live store's two copies, and in storage per copy. A
        # block's further shards grow with its traces (about 1.2 bytes a trace), within the factor.
        # Within four fifths of the volume.
        sts, rate, burst, levels = self.trace_limit()
        config = self.tempo_settings()
        def seconds(path):
            self.assertIn(path, config)  # set in the file, never left to a default
            # Whole hours, minutes and seconds only, so nothing the store reads differently passes.
            found = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", config[path])
            self.assertTrue(found and config[path], f"{path}: {config[path]!r}")
            h, m, s = (int(x or 0) for x in found.groups())
            return h * 3600 + m * 60 + s
        scheduler, worker = "backend_scheduler.provider.compaction.compaction.", "backend_worker.compaction."
        for key in ("block_retention", "compacted_block_retention", "compaction_window"):
            self.assertEqual(seconds(scheduler + key), seconds(worker + key), key)  # planned as carried out
        live_store = lambda key: seconds("live_store." + key)
        self.assertLessEqual(live_store("max_trace_idle"), live_store("max_trace_live"))
        block = live_store("max_block_duration")
        # A block is cut by size only past max_block_bytes: over four times what a block's time
        # can take in, against a write-ahead log measured at 1.21 times it.
        self.assertGreater(int(config["live_store.max_block_bytes"]), 4 * (rate * block + burst))
        # A span is written to a block within max_trace_live and a check; the block is cut within
        # its duration and a check; its end is its last write plus the slack.
        ends = live_store("max_trace_live") + 2 * live_store("flush_check_period") + block + live_store("wal.ingestion_time_range_slack")
        # Deleted once its end is complete_block_timeout old, at the next look, then the files after the
        # grace, checked every quarter of it.
        live = ends + live_store("complete_block_timeout") + live_store("flush_op_timeout") + live_store("block_reclaim_grace") * 5 // 4
        interval = seconds("backend_scheduler.provider.retention.interval")
        # Compaction may merge it into a block that ends a window later; retention marks that block
        # at the pass after its end is block_retention old and deletes it at the pass after
        # compacted_block_retention.
        stored = (seconds(worker + "compaction_window") + ends + seconds(worker + "block_retention") + interval
                  + seconds(worker + "compacted_block_retention") + interval)
        self.assertEqual((live, stored), (2110, 274060))
        self.assertGreater(levels, 0)  # 0 is no limit, so no bound on the copies
        self.assertNotIn("storage.trace.block.bloom_filter_shard_size_bytes", config)  # the 100 KiB default
        self.assertNotIn("storage.trace.block.bloom_filter_false_positive", config)  # 0.01: 1.2 bytes a trace
        volume = int(re.search(r"storage: (\d+)Gi", sts).group(1)) * 2**30
        # Each restart cuts a block early and starts a fresh burst, in every copy.
        restarts, copies = 10, 2 + 1 + levels
        blocks = 2 * (live // block + 1) + (1 + levels) * (stored // block + 1) + restarts * copies
        held = (1.25 * (2 * (rate * live + burst) + (1 + levels) * (rate * stored + burst) + restarts * copies * burst)
                + blocks * 128 * 2**10)
        self.assertLessEqual(held, 0.8 * volume)

    def test_a_traces_batch_fits_the_local_burst_and_the_message_limit(self):
        _, _, burst, _ = self.trace_limit()
        batch = collector()["exporters"]["otlp_grpc/traces"]["sending_queue"]["batch"]
        self.assertEqual(batch["sizer"], "bytes")
        self.assertLessEqual(batch["min_size"], batch["max_size"])
        self.assertLessEqual(batch["max_size"], burst)
        config = self.one("traces", "ConfigMap", "tempo-config")
        limit = int(re.search(r"max_recv_msg_size_mib: (\d+)", config).group(1)) * 2**20
        self.assertLessEqual(batch["max_size"], limit)
        self.assertLessEqual(burst, limit)  # a larger burst would count for nothing

    def test_the_log_store_keeps_seven_days_and_reports_nothing_home(self):
        doc = self.one("logs", "ConfigMap", "loki-config")
        self.assertIn("retention_period: 168h", doc)
        self.assertRegex(doc, r"compactor:\n(?:\s+.+\n)*?\s+retention_enabled: true")
        self.assertRegex(doc, r"analytics:\n\s+reporting_enabled: false")
        self.assertIn("auth_enabled: false", doc)
        sts = self.one("logs", "StatefulSet", "loki")
        self.assertIn("storage: 10Gi", sts)
        self.assertIn("mountPath: /loki", sts)

    def test_the_trace_store_keeps_three_days_and_reports_nothing_home(self):
        doc = self.one("traces", "ConfigMap", "tempo-config")
        self.assertEqual(doc.count("block_retention: 72h"), 2)  # planned by the scheduler, done by the worker
        self.assertRegex(doc, r"usage_report:\n\s+reporting_enabled: false")
        self.assertIn("storage: 10Gi", self.one("traces", "StatefulSet", "tempo"))
        self.assertIn("mountPath: /var/tempo", self.one("traces", "StatefulSet", "tempo"))

    def test_only_the_collector_reads_the_gateways_metrics(self):
        doc = self.one("gateway", "NetworkPolicy", "agentgateway-proxy")
        rules = doc[doc.index("\n  ingress:"):doc.index("\n  podSelector:")]
        open_rule, metrics_rule = rules.split("\n  - ")[1:]
        self.assertNotIn("from:", open_rule)
        self.assertEqual(sorted(re.findall(r"port: (\d+)", open_rule)), ["15021", "80"])
        self.assertRegex(metrics_rule, r"kubernetes.io/metadata.name: telemetry\n\s+podSelector:\n\s+matchLabels:\n\s+app: otel-collector")
        self.assertEqual(re.findall(r"port: (\d+)", metrics_rule), ["15020"])

    def test_only_the_collectors_and_grafana_reach_the_store(self):
        # The whole spec, so no added rule (an empty one admits everyone) or extra port gets through.
        doc = self.one("metrics", "NetworkPolicy", "prometheus")
        self.assertEqual(doc[doc.index("spec:"):].rstrip(), """spec:
  egress:
  - ports:
    - port: 53
      protocol: UDP
    - port: 53
      protocol: TCP
    to:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: kube-system
      podSelector:
        matchLabels:
          k8s-app: kube-dns
  - ports:
    - port: 9093
      protocol: TCP
    to:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: alerts
      podSelector:
        matchLabels:
          app: alertmanager
  ingress:
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: telemetry
      podSelector:
        matchLabels:
          app: otel-collector
    ports:
    - port: 9090
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: telemetry
      podSelector:
        matchLabels:
          app: identity-volume
    ports:
    - port: 9090
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: dashboards
      podSelector:
        matchLabels:
          app: grafana
    ports:
    - port: 9090
  podSelector:
    matchLabels:
      app: prometheus
  policyTypes:
  - Ingress
  - Egress""")

    def test_nothing_is_exposed_outside_the_cluster(self):
        for module in ("telemetry", "metrics", "traces", "logs"):
            docs = self.docs[module]
            self.assertFalse([d for d in docs if re.search(r"^kind: (Ingress|HTTPRoute)$", d, re.M)], module)
            self.assertFalse([d for d in docs if re.search(r"type: (LoadBalancer|NodePort)", d)], module)

    def test_the_store_keeps_a_bounded_amount(self):
        doc = self.one("metrics", "StatefulSet", "prometheus")
        self.assertIn("--storage.tsdb.retention.time=15d", doc)
        self.assertIn("--storage.tsdb.retention.size=8GB", doc)
        self.assertIn("storage: 10Gi", doc)

    def test_every_container_runs_pinned_and_without_privileges(self):
        for module in ("telemetry", "metrics", "traces", "logs"):
            for d in self.docs[module]:
                for image in re.findall(r"image: (\S+)", d):
                    self.assertRegex(image, r":[\w.-]+@sha256:[0-9a-f]{64}$", module)
                if re.search(r"^kind: (Deployment|StatefulSet)$", d, re.M):
                    self.assertIn("runAsNonRoot: true", d)
                    # Every container, sidecars included, is locked down.
                    for c in containers(d):
                        for line in ("readOnlyRootFilesystem: true", "allowPrivilegeEscalation: false", "- ALL"):
                            self.assertIn(line, c, module)

    def test_the_trace_stores_volume_sidecar_reads_only_its_volume(self):
        doc = self.one("traces", "StatefulSet", "tempo")
        side = [c for c in containers(doc) if re.search(r"(?m)^        name: volume-metrics$", c)]
        self.assertEqual(len(side), 1)
        side = side[0]
        self.assertRegex(side, r"image: quay\.io/prometheus/node-exporter:v[\d.]+@sha256:[0-9a-f]{64}")
        for arg in ("--collector.disable-defaults", "--collector.filesystem",
                    "--collector.filesystem.mount-points-include=^/var/tempo$", "--web.disable-exporter-metrics"):
            self.assertIn(f"- {arg}\n", side)
        self.assertEqual(re.findall(r"- mountPath: (\S+)\n\s+name: (\S+)\n\s+readOnly: (\S+)", side),
                         [("/var/tempo", "data", "true")])
        self.assertIn("memory: 64Mi", side)


if __name__ == "__main__":
    unittest.main()
