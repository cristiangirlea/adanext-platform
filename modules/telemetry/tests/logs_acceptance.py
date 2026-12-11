#!/usr/bin/env python3
"""The log pipeline's acceptance check: the gateway's recent access log lines are in the log store,
each with the company, and nothing in them looks like a secret (no query string, no
credential-like key, no token-like value).

Run it against an installed platform with the gateway, logs and telemetry modules enabled, within
a few minutes of some calls through the gateway (the gateway's own acceptance check makes some):

  kubectl -n logs port-forward statefulset/loki 3100:3100 &
  python modules/telemetry/tests/logs_acceptance.py [--loki http://127.0.0.1:3100] [--minutes 15]

LOKI_URL also sets the store's address. Standard library only; it only reads. Exit 0 when every
check passes.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(os.path.dirname(HERE), "base", "collector.json")
SELECTOR = '{service_name="agentgateway"}'
# Lines per request, and the most it reads; past that it fails rather than check a sample.
PAGE = 1000
MAX_LINES = 20000
# The store writes attribute names with "_" for ".", so url.query arrives as url_query.
QUERY_KEY = "url_query"
URI_KEYS = ("url_path", "http_path", "url_full", "mcp_resource_uri")


class Failed(Exception):
    pass


def patterns():
    """The guard's credential-key and token-value patterns, read from the collector's configuration."""
    with open(CONFIG, encoding="utf-8") as f:
        config = json.load(f)
    statements = [s for group in config["processors"]["transform/secrets"]["log_statements"]
                  for s in group["statements"]]
    # The credential pattern is the case-insensitive one; the others remove named fields.
    keys = {m.group(1) for s in statements
            if (m := re.fullmatch(r'delete_matching_keys\(log\.attributes, "(\(\?i\).*)"\)', s))}
    values = {m.group(1) for s in statements
              if (m := re.fullmatch(r'replace_all_patterns\(log\.attributes, "value", "(.*)", "\[redacted\]"\)', s))}
    if len(keys) != 1 or len(values) != 1:
        raise Failed(f"{CONFIG}: cannot find the log guard's patterns")
    return re.compile(keys.pop()), re.compile(values.pop())


def page(base, start, end):
    query = {"query": SELECTOR, "limit": PAGE, "start": start, "end": end, "direction": "backward"}
    url = f"{base}/loki/api/v1/query_range?" + urllib.parse.urlencode(query)
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = json.load(r)
    except (OSError, ValueError) as e:
        raise Failed(f"{base}: cannot read the store ({type(e).__name__})")
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or body.get("status") != "success" or not isinstance(data.get("result"), list):
        raise Failed(f"{base}: unexpected answer from the store")
    entries = []
    for stream in data["result"]:
        fields = stream.get("stream") if isinstance(stream, dict) else None
        values = stream.get("values") if isinstance(stream, dict) else None
        if not isinstance(fields, dict) or not isinstance(values, list):
            raise Failed(f"{base}: unexpected stream in the store's answer")
        for value in values:
            if not (isinstance(value, list) and len(value) >= 2 and isinstance(value[0], str)
                    and re.fullmatch(r"[0-9]{1,20}", value[0]) and isinstance(value[1], str)):
                raise Failed(f"{base}: unexpected entry in the store's answer")
            entries.append((int(value[0]), value[1], fields))
    return entries


def lines(base, minutes):
    """Every gateway line in the window, newest first, read page by page."""
    end = time.time_ns()
    start = end - minutes * 60 * 10**9
    seen = set()
    while True:
        entries = page(base, start, end)
        new = 0
        for ts, line, fields in entries:
            key = (ts, line, tuple(sorted((k, str(v)) for k, v in fields.items())))
            if key in seen:
                continue
            seen.add(key)
            new += 1
            if len(seen) > MAX_LINES:
                raise Failed(f"more than {MAX_LINES} gateway log lines in {minutes} minutes: run it with a smaller --minutes")
            yield ts, line, fields
        if len(entries) < PAGE:
            return
        if not new:
            raise Failed(f"at least {PAGE} lines share one instant, so not every line could be read: "
                         "run it again with a smaller --minutes")
        # One past the oldest, so a line sharing its instant is read again (and skipped), never missed.
        end = min(ts for ts, _, _ in entries) + 1


def check(base, minutes):
    cred, token = patterns()
    problems, count = [], 0
    for ts, line, fields in lines(base, minutes):
        count += 1
        # Named by time only: a failing line may hold the very secret, so its text is never printed.
        where = f"the line at {ts}"
        if not fields.get("company"):
            problems.append(f"{where} has no company")
        if fields.get("scope_name") != "gateway":
            problems.append(f"{where} has a scope the guard did not set")
        # Keys are named only when they are this check's own; any other key may hold anything.
        if any(key == QUERY_KEY or key.startswith(QUERY_KEY + "_") for key in fields):
            problems.append(f"{where} keeps {QUERY_KEY}")
        for key, text in fields.items():
            # The store wrote "." as "_". A list index ("token_0") can only have been flattened, so it
            # is read back as dotted; any other "_" may have been one already, so it is left as it is.
            if cred.search(key) or cred.search(re.sub(r"_([0-9]+)(?=_|$)", r".\1", key)):
                problems.append(f"{where} keeps a key that looks like a credential")
            if token.search(str(text)):
                problems.append(f"{where} has a token-like value in a field")
        for key in URI_KEYS:
            if "?" in str(fields.get(key, "")):
                problems.append(f"{where} keeps a query string in {key}")
        if "?" in line:
            problems.append(f"{where} keeps a query string in its text")
        if token.search(line):
            problems.append(f"{where} has a token-like value in its text")
    if not count:
        return [f"no gateway log line in the last {minutes} minutes: make a call through the gateway, then run this again"]
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--loki", default=os.environ.get("LOKI_URL", "http://127.0.0.1:3100"))
    p.add_argument("--minutes", type=int, default=15)
    args = p.parse_args(argv)
    try:
        problems = check(args.loki.rstrip("/"), args.minutes)
    except Failed as e:
        problems = [str(e)]
    for line in problems:
        print(f"FAIL {line}", file=sys.stderr)
    if problems:
        return 1
    print("PASS the gateway's recent log lines are in the store, each with its company, and none holds a secret")
    return 0


if __name__ == "__main__":
    sys.exit(main())
