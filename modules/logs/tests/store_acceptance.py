#!/usr/bin/env python3
"""The log store's acceptance check: Loki is ready and runs the configuration this module ships:
seven days of retention applied by the compactor, usage reporting off, the paths it writes (chunks,
rules, WAL, index, compactor) under the volume, the local profile's limit on what it takes in, and one tenant (a query without a tenant
header is answered).

Run it against an installed platform with the logs module enabled:

  kubectl -n logs port-forward statefulset/loki 3100:3100 &
  python modules/logs/tests/store_acceptance.py [--loki http://127.0.0.1:3100]

LOKI_URL also sets the store's address. Standard library only; it only reads. Exit 0 when every
check passes.
"""
import argparse
import json
import os
import sys
import urllib.request

# Dotted paths and values as the store's /config prints them.
EXPECTED = {
    "limits_config.retention_period": "1w",
    "compactor.retention_enabled": "true",
    "compactor.working_directory": "/loki/compactor",
    "analytics.reporting_enabled": "false",
    "common.path_prefix": "/loki",
    "common.storage.filesystem.chunks_directory": "/loki/chunks",
    "common.storage.filesystem.rules_directory": "/loki/rules",
    "storage_config.filesystem.directory": "/loki/chunks",
    "storage_config.tsdb_shipper.active_index_directory": "/loki/tsdb-shipper-active",
    "storage_config.tsdb_shipper.cache_location": "/loki/tsdb-shipper-cache",
    "ingester.wal.dir": "/loki/wal",
    "ingester.max_chunk_age": "2h0m0s",
    "compactor.retention_delete_delay": "2h0m0s",
}
# The local profile's limit, which bounds what seven days can hold.
LOCAL = {
    "limits_config.ingestion_rate_mb": "0.012",
    "limits_config.ingestion_burst_size_mb": "4",
}


class Failed(Exception):
    pass


def get(base, path):
    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=30) as r:
            return r.read().decode("utf-8", "replace")
    except (OSError, ValueError) as e:
        raise Failed(f"{base}{path}: cannot read it ({type(e).__name__})")


def settings(text):
    """Every scalar setting of the printed configuration, by its dotted path."""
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
    config = settings(get(base, "/config"))
    for path, value in {**EXPECTED, **(LOCAL if profile == "local" else {})}.items():
        found = config.get(path)
        if found != value:
            problems.append(f"{path} is {found!r}, not {value!r}")
    try:
        labels = json.loads(get(base, "/loki/api/v1/labels"))
    except (Failed, ValueError):
        labels = None
    if not isinstance(labels, dict) or labels.get("status") != "success":
        problems.append("a query without a tenant was not answered: the store expects tenants")
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--loki", default=os.environ.get("LOKI_URL", "http://127.0.0.1:3100"))
    p.add_argument("--profile", choices=["local"], default="local", help="the profile the store runs")
    args = p.parse_args(argv)
    try:
        problems = check(args.loki.rstrip("/"), args.profile)
    except Failed as e:
        problems = [str(e)]
    for line in problems:
        print(f"FAIL {line}", file=sys.stderr)
    if problems:
        return 1
    print("PASS the log store is ready, keeps seven days within its limit, reports nothing home and has one tenant")
    return 0


if __name__ == "__main__":
    sys.exit(main())
