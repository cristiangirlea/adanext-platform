#!/usr/bin/env python3
"""The trace pipeline's acceptance check: the gateway's recent traces are in the trace store, each
call's span carries the company, and nothing in them looks like a secret (no query string, no
error text or status text, no credential-like key, no token-like value). It never prints a span's
name, key or value, only the trace id and the span's place in it. The gateway's spans for its upstream requests carry no
company at the pinned version; a trace's company is its call span's.

Run it against an installed platform with the gateway, traces and telemetry modules enabled, within
a few minutes of some calls through the gateway (the gateway's own acceptance check makes some; the
local profile traces every call):

  kubectl -n traces port-forward statefulset/tempo 3200:3200 &
  python modules/telemetry/tests/traces_acceptance.py [--tempo http://127.0.0.1:3200] [--minutes 15]

TEMPO_URL also sets the store's address. Standard library only; it only reads. Exit 0 when every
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
# The query and the error texts, with anything flattened below them; only error.type is kept. RE2 has
# no lookahead, so "anything below error but type" is spelled out.
NAMED = re.compile(r"(?s)^((url[.]query|mcp[.]error[.]message)([.]|$)|error($|[.]($|[^t]|t($|[^y])|ty($|[^p])|typ($|[^e])|type.)))")
URI_KEYS = ("url.path", "http.path", "url.full", "mcp.resource.uri")
# The newest traces it reads, at most: enough to see a pattern, few enough to stay quick.
LIMIT = 20


class Failed(Exception):
    pass


def patterns():
    """The guard's credential-key and token-value patterns, read from the collector's configuration."""
    with open(CONFIG, encoding="utf-8") as f:
        config = json.load(f)
    statements = [s for group in config["processors"]["transform/secrets"]["trace_statements"]
                  for s in group["statements"]]
    # The credential pattern is the case-insensitive one; the other removes named fields.
    keys = {m.group(1) for s in statements
            if (m := re.fullmatch(r'delete_matching_keys\(span\.attributes, "(\(\?i\).*)"\)', s))}
    values = {m.group(1) for s in statements
              if (m := re.fullmatch(r'replace_all_patterns\(span\.attributes, "value", "(.*)", "\[redacted\]"\)', s))}
    if len(keys) != 1 or len(values) != 1:
        raise Failed(f"{CONFIG}: cannot find the trace guard's patterns")
    return re.compile(keys.pop()), re.compile(values.pop())


def get(base, path, query=None):
    url = f"{base}{path}" + ("?" + urllib.parse.urlencode(query) if query else "")
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = json.load(r)
    except (OSError, ValueError) as e:
        raise Failed(f"{base}: cannot read {path} ({type(e).__name__})")
    if not isinstance(body, dict):
        raise Failed(f"{base}: unexpected answer for {path}")
    return body


def value(v):
    """An OTLP JSON attribute value as text, whatever its type."""
    if not isinstance(v, dict) or not v:
        return ""
    inner = next(iter(v.values()))
    return inner if isinstance(inner, str) else json.dumps(inner)


def check_trace(trace_id, body, cred, token):
    """Problems in one trace. Spans are named by their place in the trace, and only this check's own
    key names are printed: a span name or key may hold the very secret."""
    problems = []
    trace = body.get("trace")
    batches = trace.get("resourceSpans") if isinstance(trace, dict) else None
    if not isinstance(batches, list) or not batches:
        return [f"trace {trace_id}: no spans in the store's answer"]
    calls, number = 0, 0
    for batch in batches:
        for a in batch.get("resource", {}).get("attributes", []):
            key = a.get("key", "")
            if NAMED.search(key) or cred.search(key):
                problems.append(f"trace {trace_id}: a resource attribute looks like a credential or a query")
            if token.search(value(a.get("value"))):
                problems.append(f"trace {trace_id}: a resource attribute has a token-like value")
        for scoped in batch.get("scopeSpans", []):
            if scoped.get("scope", {}).get("name") != "gateway":
                problems.append(f"trace {trace_id}: a scope the guard did not set")
            for span in scoped.get("spans", []):
                number += 1
                where = f"trace {trace_id}: span {number}"
                pairs = [(a.get("key", ""), value(a.get("value"))) for a in span.get("attributes", [])]
                attrs = dict(pairs)
                # Pairs, not a dict: two events may use the same key.
                events = [(a.get("key", ""), value(a.get("value")))
                          for event in span.get("events", []) for a in event.get("attributes", [])]
                name = span.get("name", "")
                if span.get("kind") == "SPAN_KIND_SERVER":
                    calls += 1
                    if not attrs.get("company"):
                        problems.append(f"{where} (the call) has no company")
                if any(NAMED.search(key) for key, _ in pairs):
                    problems.append(f"{where} keeps the query or an error text")
                if (span.get("status") or {}).get("message"):
                    problems.append(f"{where} keeps its status text")
                for key, text in pairs + events:
                    if cred.search(key):
                        problems.append(f"{where} keeps a key that looks like a credential")
                    if token.search(text):
                        problems.append(f"{where} has a token-like value")
                for label, text in [("its name", name)] + [(k, v) for k, v in pairs if k in URI_KEYS]:
                    if "?" in text:
                        problems.append(f"{where} keeps a query string in {label}")
    if not calls:
        problems.append(f"trace {trace_id}: no span for the call itself")
    return problems


def check(base, minutes):
    cred, token = patterns()
    now = int(time.time())
    found = get(base, "/api/search", {"q": '{resource.service.name="agentgateway"}', "limit": LIMIT,
                                     "start": now - minutes * 60, "end": now})
    traces = found.get("traces")
    if not isinstance(traces, list):
        raise Failed(f"{base}: unexpected search answer")
    if not traces:
        return [f"no gateway trace in the last {minutes} minutes: make a call through the gateway, then run this again"]
    problems = []
    for position, t in enumerate(traces, 1):
        trace_id = t.get("traceID", "") if isinstance(t, dict) else ""
        if not isinstance(trace_id, str) or not re.fullmatch(r"[0-9a-f]{1,32}", trace_id):
            problems.append(f"the search returned a trace without a valid id (result {position})")
            continue
        problems += check_trace(trace_id, get(base, f"/api/v2/traces/{trace_id}"), cred, token)
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--tempo", default=os.environ.get("TEMPO_URL", "http://127.0.0.1:3200"))
    p.add_argument("--minutes", type=int, default=15)
    args = p.parse_args(argv)
    try:
        problems = check(args.tempo.rstrip("/"), args.minutes)
    except Failed as e:
        problems = [str(e)]
    for line in problems:
        print(f"FAIL {line}", file=sys.stderr)
    if problems:
        return 1
    print("PASS the gateway's recent traces are in the store, each call with its company, and none holds a secret")
    return 0


if __name__ == "__main__":
    sys.exit(main())
