#!/usr/bin/env python3
"""The health metrics' acceptance check: each component the collector watches (the collector itself,
the metrics, log and trace stores, which the telemetry module needs, and the identity module's
Keycloak and PostgreSQL and the ratelimit module's service, which the gateway needs) is up in the metrics store on every ready
replica, the access module's service too where it is installed, each replica sends its health now, a job sends only the metric families this check lists,
and its series carry only the label keys listed for it, never a request or a user.

Run it against an installed platform, a few minutes after the collector starts (series from an
earlier configuration count until they are 5 minutes old):

  kubectl -n metrics port-forward statefulset/prometheus 9090:9090

then, in another terminal:

  python modules/telemetry/tests/health_acceptance.py [--prometheus http://127.0.0.1:9090]

PROMETHEUS_URL also sets the store's address. Standard library only; it only reads. Exit 0 when
every check passes.
"""
import argparse
import http.client
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import route_words  # noqa: E402

JOBS = ("collector", "metrics-store", "log-store", "trace-store", "trace-store-volume", "identity",
        "identity-database", "ratelimit", "access")
# Modules nothing else needs, by the group of alerting rules each installs with itself.
OPTIONAL = {"access": "access"}
# The targets each job scrapes: one, except the identity module's, which runs two replicas of each
# and whose Services list only ready ones, and the access module's two.
TARGETS = {"identity": 2, "identity-database": 2, "access": 2}
# Series the scrape itself adds to every job.
SCRAPE = {"up", "target_info", "scrape_duration_seconds", "scrape_samples_scraped",
          "scrape_samples_post_metric_relabeling", "scrape_series_added"}
# The health jobs' metric families, written out here and not read from the collector's
# configuration, so a widened allow-list there fails this check instead of approving itself, written out: each a name the component exposes at the pinned
# version, kept with a counter's or histogram's suffixes.
FAMILIES = {
    "collector": [
        *(f"otelcol_receiver_{o}_{s}" for o in ("accepted", "refused", "failed") for s in ("spans", "metric_points", "log_records")),
        *(f"otelcol_exporter_{o}_{s}" for o in ("sent", "send_failed", "enqueue_failed") for s in ("spans", "metric_points", "log_records")),
        "otelcol_exporter_queue_size", "otelcol_exporter_queue_capacity",
        *(f"otelcol_processor_memory_limiter_{o}_{s}" for o in ("accepted", "refused") for s in ("spans", "metric_points", "log_records")),
        "otelcol_process_uptime", "otelcol_process_memory_rss",
    ],
    "metrics-store": [
        "prometheus_ready", "prometheus_build_info", "prometheus_config_last_reload_successful",
        "prometheus_tsdb_head_series", "prometheus_tsdb_storage_blocks_bytes", "prometheus_tsdb_wal_storage_size_bytes",
        "prometheus_tsdb_retention_limit_bytes", "prometheus_tsdb_compactions_failed", "prometheus_tsdb_head_truncations_failed",
        "prometheus_tsdb_wal_corruptions", "prometheus_tsdb_size_retentions", "prometheus_tsdb_time_retentions",
        "prometheus_tsdb_out_of_order_samples",
        "prometheus_rule_evaluation_failures",
        "prometheus_notifications_dropped", "prometheus_notifications_errors", "prometheus_notifications_queue_length",
        "prometheus_notifications_queue_capacity", "prometheus_notifications_alertmanagers_discovered",
        "process_resident_memory_bytes",
    ],
    "log-store": [
        "loki_build_info", "loki_panic", "loki_discarded_samples", "loki_discarded_bytes",
        "loki_distributor_bytes_received", "loki_distributor_lines_received",
        "loki_ingester_wal_disk_usage_percent", "loki_ingester_wal_disk_full_failures",
        "loki_ingester_chunks_flush_failures", "loki_ingester_flush_queue_length", "loki_ingester_memory_streams",
        "loki_compactor_apply_retention_last_successful_run_timestamp_seconds",
        "process_resident_memory_bytes",
    ],
    "trace-store": [
        "tempo_build_info", "tempo_live_store_ready", "tempo_live_store_local_failed_flushes",
        "tempo_live_store_failed_completions", "tempo_live_store_complete_queue_length",
        "tempo_live_store_local_flush_failed_retries",
        "tempo_live_store_blocks_completed", "tempo_live_store_local_blocks_flushed",
        "tempo_live_store_blocks_cleared",
        "tempo_distributor_spans_received", "tempo_discarded_spans",
        "tempodb_retention_deleted", "tempodb_retention_errors", "tempodb_retention_marked_for_deletion",
        "tempodb_retention_duration_seconds",
        "tempodb_compaction_errors", "tempodb_blocklist_length",
        "process_resident_memory_bytes",
    ],
    # The trace store's volume, from its sidecar: the store reports no use of its own.
    "trace-store-volume": [
        "node_filesystem_avail_bytes", "node_filesystem_size_bytes", "node_filesystem_device_error",
    ],
    # Keycloak: its requests (by route template, method and status) and its database pool.
    "identity": [
        "http_server_requests_seconds", "agroal_active_count", "agroal_available_count", "agroal_awaiting_count",
    ],
    # Each PostgreSQL instance, from the operator's instance manager: up, its role, whether a replica
    # streams (the identity module's own query) and its lag, the space its databases and
    # write-ahead log take, and when the newest verified backup, and its newest copy
    # outside the cluster, were taken.
    "identity-database": [
        "cnpg_collector_up", "cnpg_collector_pg_wal", "cnpg_pg_replication_lag", "cnpg_pg_replication_in_recovery",
        "cnpg_pg_wal_receiver_streaming", "cnpg_pg_database_size_bytes",
        # Present once a scheduled backup was verified, or its copies were set up, so they are not among the required ones below.
        "cnpg_identity_backup_verified_seconds", "cnpg_identity_backup_copy_data_seconds",
    ],
    # The shared rate-limit count: how long its answers to the gateway and its store's commands
    # take, and the store connections it lost. Its counts per user or company are not exported.
    "ratelimit": [
        "ratelimit_service_response_time_seconds", "ratelimit_redis_cmd_time_seconds",
        "ratelimit_redis_pool_cx_local_close_error",
    ],
    # The access service: the space of its audit volume and whether it takes records.
    # When its copies outside the cluster were complete is there only once they are set up.
    "access": ["access_audit_free_bytes", "access_audit_size_bytes", "access_audit_healthy", "access_audit_copied_seconds"],
}
SUFFIXES = "(_total|_bucket|_count|_sum)?"
# The label keys these families carry: their builds, the parts of a component they count (a
# receiver, an exporter, a rule group), the endpoint an exporter sends to, and a store's own settings and
# outcomes for its one tenant. Keycloak's requests carry a route template, never a realm or a path
# a caller chose (an unknown path is NOT_FOUND, an unknown method UNKNOWN), a method, a status and
# its outcome; its pool, the data source's name. PostgreSQL's carry the cluster's name, a database's
# name and which value of the write-ahead log a series is. None names a request or a user. The
# rate-limit service's carry the gRPC method it answered and its store's pool. The identity and
# ratelimit jobs have keys of their own; every other job has LABELS.
LABELS = ["alertmanager", "block_type", "branch", "data_type", "device", "device_error", "exporter", "format", "fstype",
          "goarch", "goos", "goversion", "is_internal_stream", "mountpoint", "otel_signal", "policy", "processor", "reason",
          "receiver", "retention_hours", "revision", "rule_group", "server_address", "server_port", "tags", "tenant",
          "transport", "type", "url_path", "version"]
JOB_LABELS = {"identity": ["datasource", "method", "outcome", "status", "uri"],
              "identity-database": ["cluster", "datname", "value"],
              "ratelimit": ["grpc_method", "pool"]}
# Keycloak's routes: a fallback for a path no route matched, or a route whose parts are templates
# (`{realm}`, `{path:.*}`) or the static words of the pinned Keycloak's routes, kept in
# keycloak-route-words.txt (route_words.py writes it from the image). The first part is one of
# Keycloak's roots, and the realm's place is always `{realm}`. A realm's name, or a path a caller
# chose, is none of them; a Keycloak upgrade regenerates the words.
FALLBACKS = ["NOT_FOUND", "REDIRECTION", "UNKNOWN", "root"]
# The management port's own routes, which are not in Keycloak's @Path values.
MANAGEMENT = ["/metrics", "/health", "/health/live", "/health/ready", "/health/started"]
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "keycloak-route-words.txt"), encoding="utf-8") as _f:
    ROUTE_WORDS = frozenset(w for w in _f.read().split("\n") if w and not w.startswith("#"))


def is_route(uri):
    """Whether a `uri` label is a fallback or one of Keycloak's routes (see ROUTE_WORDS)."""
    if uri in FALLBACKS or uri in MANAGEMENT:
        return True
    if not uri.startswith("/") or "//" in uri:
        return False
    found = route_words.parts(uri)
    if not found or not all(p in ROUTE_WORDS or route_words.is_template(p) for p in found):
        return False
    first, rest = found[0], found[1:]
    if first == "realms":
        return rest[:1] == ["{realm}"]
    if first == "admin":
        return rest in ([], ["realms"]) or rest[:1] == ["{realm}"] or rest[:2] == ["realms", "{realm}"]
    if first == "resources":
        return bool(rest) and all(route_words.is_template(p) for p in rest)
    return False


# Label keys every series may carry besides those: the name, the scrape target, and a bucket's.
TARGET = ["__name__", "job", "instance", "le", "quantile", "server_address", "server_port", "url_scheme"]
# What each job must send now: its health in use, beyond being up.
REQUIRED = {
    "collector": ["otelcol_receiver_accepted_metric_points", "otelcol_receiver_refused_metric_points",
                  "otelcol_exporter_sent_metric_points", "otelcol_exporter_queue_size", "otelcol_process_uptime"],
    "metrics-store": ["prometheus_ready", "prometheus_tsdb_head_series", "prometheus_tsdb_storage_blocks_bytes"],
    "log-store": ["loki_build_info", "loki_ingester_wal_disk_usage_percent", "loki_ingester_flush_queue_length"],
    "trace-store": ["tempo_build_info", "tempo_live_store_ready", "tempo_live_store_complete_queue_length"],
    "trace-store-volume": ["node_filesystem_avail_bytes", "node_filesystem_size_bytes"],
    "identity": ["http_server_requests_seconds", "agroal_available_count", "agroal_awaiting_count"],
    "identity-database": ["cnpg_collector_up", "cnpg_pg_replication_in_recovery", "cnpg_pg_wal_receiver_streaming",
                          "cnpg_pg_database_size_bytes", "cnpg_collector_pg_wal"],
    # Both appear once the gateway has asked for a count; the lost connections only after a loss.
    "ratelimit": ["ratelimit_service_response_time_seconds", "ratelimit_redis_cmd_time_seconds"],
    "access": ["access_audit_free_bytes", "access_audit_size_bytes", "access_audit_healthy"],
}
# Values a replica must report now: PostgreSQL up in each instance, not only its manager.
# Required families the rules and panels read by their exact name: a summary's or counter's
# suffixed series (`_count`, `_total`) does not stand in for them.
GAUGES = {
    "identity": ["agroal_available_count", "agroal_awaiting_count"],
    "identity-database": ["cnpg_collector_up", "cnpg_pg_replication_in_recovery", "cnpg_pg_wal_receiver_streaming",
                          "cnpg_pg_database_size_bytes", "cnpg_collector_pg_wal"],
    "access": ["access_audit_free_bytes", "access_audit_size_bytes", "access_audit_healthy"],
}
VALUES = {"identity-database": {"cnpg_collector_up": "1"}, "access": {"access_audit_healthy": "1"}}


class Failed(Exception):
    pass


def family(job):
    return re.compile("(" + "|".join(FAMILIES[job]) + ")" + SUFFIXES)


def ask(base, path, query):
    url = f"{base}{path}?" + urllib.parse.urlencode(query)
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = json.load(r)
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise Failed(f"{base}{path}: cannot read it ({type(e).__name__})")
    if not isinstance(body, dict) or body.get("status") != "success":
        raise Failed(f"{base}{path}: unexpected answer: {str(body)[:200]}")
    return body.get("data")


def current(base, query):
    """The samples an instant query returns now: only series the store has heard of lately."""
    data = ask(base, "/api/v1/query", {"query": query})
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, list) or not all(isinstance(r, dict) and isinstance(r.get("metric"), dict) for r in result):
        raise Failed(f"{base}: unexpected answer for {query}")
    return result


def groups(base):
    """The names of the rule groups the store has loaded."""
    data = ask(base, "/api/v1/rules", {"type": "alert"})
    found = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(found, list) or not all(
            isinstance(g, dict) and isinstance(g.get("name"), str) and g["name"] for g in found):
        raise Failed(f"{base}: unexpected answer for the rules")
    return {g["name"] for g in found}


def volumes(base):
    """Match both gauges on the same node. Two samples of a moving claim still count once."""
    pairs = {}
    for sample in current(base, '{job="identity-volume",__name__!~"target_info|ALERTS|ALERTS_FOR_STATE"}'):
        labels = sample["metric"]
        claim = labels.get("persistentvolumeclaim", "")
        node = labels.get("instance", "")
        name = labels.get("__name__")
        if (set(labels) != {"job", "instance", "__name__", "persistentvolumeclaim"} or not node
                or not re.fullmatch(r"keycloak-db-[1-9][0-9]*", claim)
                or name not in ("kubelet_volume_stats_available_bytes", "kubelet_volume_stats_capacity_bytes")):
            return ["identity-volume: unexpected series or labels"]
        try:
            value = float(sample["value"][1])
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            return ["identity-volume: invalid byte count"]
        if not math.isfinite(value) or value < 0 or (name.endswith("_capacity_bytes") and value == 0):
            return ["identity-volume: invalid byte count"]
        pairs.setdefault((claim, node), set()).add(name)
    claims = {claim for (claim, _), names in pairs.items() if len(names) == 2}
    if len(claims) < TARGETS["identity-database"]:
        return ["identity-volume: missing paired measurements for database claims"]
    return []


def check(base):
    """The problems found, one line each, empty when every check passes; and the jobs left out."""
    problems, absent = [], []
    for job in JOBS:
        allowed_keys = set(TARGET) | set(JOB_LABELS.get(job, LABELS))
        up = current(base, f'up{{job="{job}"}}')
        if not up:
            if job in OPTIONAL and OPTIONAL[job] not in groups(base):
                absent.append(job)
                continue
            problems.append(f"{job}: no current sample: the collector has not scraped it in the last 5 "
                            "minutes (is the collector running, and its log free of errors?)")
            continue
        down = [r["metric"].get("instance", "?") for r in up if r.get("value", [0, "0"])[1] != "1"]
        if down:
            problems.append(f"{job}: down at {', '.join(sorted(down))}")
        wanted = TARGETS.get(job, 1)
        if len(up) < wanted:
            problems.append(f"{job}: {len(up)} of its {wanted} replicas scraped (is each one running, "
                            "and listed by its Service?)")
        # Only current samples: a series the store still lists may have stopped long ago. The
        # store's own alert series copy the job label of what they alert on; they are not scraped.
        found = current(base, f'{{job="{job}",__name__!~"ALERTS|ALERTS_FOR_STATE"}}')
        series = [r["metric"] for r in found]
        names = {m.get("__name__", "") for m in series} - SCRAPE
        keep = family(job)
        extra = sorted(n for n in names if not keep.fullmatch(n))
        if extra:
            problems.append(f"{job}: metrics its job does not allow: {', '.join(extra)}")
        # Each replica sends its health: one replica's series must not stand in for another's.
        for instance in sorted({r["metric"].get("instance", "?") for r in up}):
            mine = [r for r in found if r["metric"].get("instance") == instance]
            have = {r["metric"].get("__name__", "") for r in mine}
            missing = [f for f in REQUIRED[job] if f not in have and (
                f in GAUGES.get(job, []) or not any(re.fullmatch(f + SUFFIXES, n) for n in have))]
            if missing:
                problems.append(f"{job}: no current {', '.join(missing)} from {instance}")
            for name, want in VALUES.get(job, {}).items():
                bad = [r["value"][1] for r in mine if r["metric"].get("__name__") == name and r["value"][1] != want]
                if bad:
                    problems.append(f"{job}: {name} is {bad[0]} at {instance}, not {want}")
        keys = sorted({k for m in series for k in m} - allowed_keys)
        if keys:
            problems.append(f"{job}: labels nobody has checked: {', '.join(keys)}")
        routes = sorted({m["uri"] for m in series if "uri" in m and not is_route(m["uri"])})
        if routes:
            problems.append(f"{job}: routes that are not a template: {len(routes)} (values not shown)")
    return problems + volumes(base), absent


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--prometheus", default=os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090"))
    args = p.parse_args(argv)
    try:
        problems, absent = check(args.prometheus.rstrip("/"))
    except Failed as e:
        problems, absent = [str(e)], []
    for line in problems:
        print(f"FAIL {line}", file=sys.stderr)
    if problems:
        return 1
    print(f"PASS {', '.join(j for j in JOBS if j not in absent)} and identity-volume: current health with checked labels")
    for job in absent:
        print(f"SKIP {job}: the module is not installed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
