#!/usr/bin/env python3
"""The health metrics' acceptance check: each observability component the collector watches (the
collector itself and the metrics, log and trace stores, which the telemetry module needs) is up in
the metrics store, sends its health now, sends only the metric families this check lists, and its
series carry only label keys that name parts of a component, never a request.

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
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

JOBS = ("collector", "metrics-store", "log-store", "trace-store", "trace-store-volume")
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
}
SUFFIXES = "(_total|_bucket|_count|_sum)?"
# The label keys these families carry: their builds, the parts of a component they count (a
# receiver, an exporter, a rule group), the endpoint an exporter sends to, and a store's own settings and
# outcomes for its one tenant. None names a request.
LABELS = ["alertmanager", "block_type", "branch", "data_type", "device", "device_error", "exporter", "format", "fstype", "goarch", "goos", "goversion",
          "is_internal_stream", "mountpoint", "otel_signal", "policy", "processor", "reason", "receiver", "retention_hours",
          "revision", "rule_group", "server_address", "server_port", "tags", "tenant", "transport", "type", "url_path", "version"]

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
}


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


def check(base):
    """The problems found, one line each; empty when every check passes."""
    problems = []
    allowed_keys = set(TARGET) | set(LABELS)
    for job in JOBS:
        up = current(base, f'up{{job="{job}"}}')
        if not up:
            problems.append(f"{job}: no current sample: the collector has not scraped it in the last 5 "
                            "minutes (is the collector running, and its log free of errors?)")
            continue
        down = [r["metric"].get("instance", "?") for r in up if r.get("value", [0, "0"])[1] != "1"]
        if down:
            problems.append(f"{job}: down at {', '.join(sorted(down))}")
        # Only current samples: a series the store still lists may have stopped long ago.
        series = [r["metric"] for r in current(base, f'{{job="{job}"}}')]
        names = {m.get("__name__", "") for m in series} - SCRAPE
        keep = family(job)
        extra = sorted(n for n in names if not keep.fullmatch(n))
        if extra:
            problems.append(f"{job}: metrics its job does not allow: {', '.join(extra)}")
        missing = [f for f in REQUIRED[job] if not any(re.fullmatch(f + SUFFIXES, n) for n in names)]
        if missing:
            problems.append(f"{job}: no current {', '.join(missing)}")
        keys = sorted({k for m in series for k in m} - allowed_keys)
        if keys:
            problems.append(f"{job}: labels nobody has checked: {', '.join(keys)}")
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--prometheus", default=os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090"))
    args = p.parse_args(argv)
    try:
        problems = check(args.prometheus.rstrip("/"))
    except Failed as e:
        problems = [str(e)]
    for line in problems:
        print(f"FAIL {line}", file=sys.stderr)
    if problems:
        return 1
    print(f"PASS {', '.join(JOBS)}: up, sending their health, with only allowed metrics and checked labels")
    return 0


if __name__ == "__main__":
    sys.exit(main())
