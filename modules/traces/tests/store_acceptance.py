#!/usr/bin/env python3
"""The trace store's acceptance check: Tempo is ready and runs the configuration this module ships:
72 hours of retention applied by its worker and not overridden, the times the local limit is
computed from, usage reporting off, the paths it writes under the volume, the local profile's limit
on what it takes in and on compaction, and one tenant (a search without a tenant header is answered).

Run it against an installed platform with the traces module enabled. In one terminal:

  kubectl -n traces port-forward statefulset/tempo 3200:3200

and once it prints "Forwarding from", in another:

  python modules/traces/tests/store_acceptance.py [--tempo http://127.0.0.1:3200]

TEMPO_URL also sets the store's address. Standard library only; it only reads. Exit 0 when every
check passes.
"""
import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.request

# Dotted paths and values as the store's /status/config prints them.
EXPECTED = {
    "backend_scheduler.provider.compaction.compaction.block_retention": "72h0m0s",
    "backend_worker.compaction.block_retention": "72h0m0s",
    "backend_scheduler.provider.compaction.compaction.compacted_block_retention": "1h0m0s",
    "backend_worker.compaction.compacted_block_retention": "1h0m0s",
    "backend_scheduler.provider.compaction.compaction.compaction_window": "1h0m0s",
    "backend_worker.compaction.compaction_window": "1h0m0s",
    "backend_scheduler.provider.retention.interval": "1h0m0s",
    "live_store.max_trace_live": "30s",
    "live_store.max_trace_idle": "5s",
    "live_store.flush_check_period": "5s",
    "live_store.max_block_duration": "5m0s",
    "live_store.max_block_bytes": "52428800",
    "storage.trace.block.bloom_filter_shard_size_bytes": "102400",
    "storage.trace.block.bloom_filter_false_positive": "0.01",
    "live_store.complete_block_timeout": "20m0s",
    "live_store.flush_op_timeout": "5m0s",
    "live_store.block_reclaim_grace": "2m0s",
    "live_store.wal.ingestion_time_range_slack": "2m0s",
    "usage_report.reporting_enabled": "false",
    # No overrides from a file or the API: they could change the retention or write elsewhere.
    "overrides.per_tenant_override_config": "",
    "overrides.user_configurable_overrides.enabled": "false",
    "storage.trace.backend": "local",
    "storage.trace.local.path": "/var/tempo/traces",
    "storage.trace.wal.path": "/var/tempo/wal",
    "live_store.wal.path": "/var/tempo/live-store/traces",
    "live_store.shutdown_marker_dir": "/var/tempo/live-store/shutdown-marker",
    "block_builder.wal.path": "/var/tempo/block-builder/traces",
    "backend_scheduler.local_work_path": "/var/tempo",
}
# Overrides the store prints only when set; the worker would use them in place of the retention.
UNSET = "overrides.defaults.compaction."
# The local profile's limits, which bound what 72 hours can hold.
LOCAL = {
    "overrides.defaults.ingestion.rate_limit_bytes": "7500",
    "overrides.defaults.ingestion.burst_size_bytes": "4194304",
    "backend_scheduler.provider.compaction.max_compaction_level": "2",
}


# Seconds to wait for each answer.
TIMEOUT = 30


class Failed(Exception):
    pass


def get(base, path):
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=TIMEOUT) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise Failed(f"{base}{path}: answered {e.code}")
    except (OSError, ValueError, http.client.HTTPException) as e:  # HTTPException: a cut-off or malformed answer
        raise Failed(f"{base}{path}: cannot read it ({type(e).__name__})")


def settings(text):
    """Every scalar setting of the printed configuration, by its dotted path. List items are skipped;
    what is written under one nests under the list's own key."""
    out, stack = {}, []
    for line in text.splitlines():
        body = line.lstrip(" ")
        if not body or body.startswith(("#", "- ")) or ":" not in body:
            continue
        indent = len(line) - len(body)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        key, _, value = body.partition(":")
        value = value.strip()
        if value:
            out[".".join([k for _, k in stack] + [key])] = value.strip('"')
        else:
            stack.append((indent, key))
    return out


def check(base, profile):
    problems = []
    get(base, "/ready")
    config = settings(get(base, "/status/config"))
    for path, value in {**EXPECTED, **(LOCAL if profile == "local" else {})}.items():
        found = config.get(path)
        if found != value:
            problems.append(f"{path} is {found!r}, not {value!r}")
    for path in sorted(p for p in config if p.startswith(UNSET)):
        problems.append(f"{path} is set: it overrides the retention")
    try:
        found = json.loads(get(base, "/api/search?limit=1"))
    except Failed as e:
        if str(e).endswith("answered 401"):
            return problems + ["a search without a tenant was refused: the store expects tenants"]
        return problems + [str(e)]
    except ValueError:
        found = None
    if not isinstance(found, dict) or not isinstance(found.get("traces"), list):
        problems.append("a search was answered with something other than a search result")
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--tempo", default=os.environ.get("TEMPO_URL", "http://127.0.0.1:3200"))
    p.add_argument("--profile", choices=["local"], default="local", help="the profile the store runs")
    args = p.parse_args(argv)
    try:
        problems = check(args.tempo.rstrip("/"), args.profile)
    except Failed as e:
        problems = [str(e)]
    for line in problems:
        print(f"FAIL {line}", file=sys.stderr)
    if problems:
        return 1
    print("PASS the trace store is ready, keeps 72 hours within its limit, reports nothing home and has one tenant")
    return 0


if __name__ == "__main__":
    sys.exit(main())
