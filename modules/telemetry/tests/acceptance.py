#!/usr/bin/env python3
"""The telemetry pipeline's acceptance check: the gateway's metrics reach the metrics store,
labelled by company, with no label the collector's guard does not allow.

Run it against an installed platform with the gateway, metrics and telemetry modules enabled,
after some calls through the gateway (the gateway's own acceptance check makes some):

  kubectl -n metrics port-forward statefulset/prometheus 9090:9090 &
  python modules/telemetry/tests/acceptance.py [--prometheus http://127.0.0.1:9090]

PROMETHEUS_URL also sets the store's address. Standard library only; it only reads. Exit 0 when
every check passes.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(os.path.dirname(HERE), "base", "collector.json")
# Labels every stored series may carry besides the guard's: the name, the scrape target's, and the
# bucket and quantile labels the store gives a histogram's or summary's series.
ALWAYS = {"__name__", "job", "instance", "le", "quantile"}
# Labels target_info may carry: the scrape target's address, never anything the source sent.
TARGET_INFO = {"server_address", "server_port", "url_scheme"}


class Failed(Exception):
    pass


def guard():
    """The collector's allow-list for datapoint labels, read from its configuration."""
    with open(CONFIG, encoding="utf-8") as f:
        config = json.load(f)
    for group in config["processors"]["transform/labels"]["metric_statements"]:
        if group["context"] != "datapoint":
            continue
        for s in group["statements"]:
            m = re.fullmatch(r'keep_matching_keys\(datapoint\.attributes, "(.*)"\)', s)
            if m:
                return re.compile(m.group(1))
    raise Failed(f"{CONFIG}: no label guard found")


def series(base, match):
    url = f"{base}/api/v1/series?" + urllib.parse.urlencode({"match[]": match})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = json.load(r)
    except (OSError, ValueError) as e:
        raise Failed(f"{base}: cannot read series {match} ({e})")
    if not isinstance(body, dict) or body.get("status") != "success" or not isinstance(body.get("data"), list):
        raise Failed(f"{base}: unexpected answer for {match}: {str(body)[:200]}")
    return body["data"]


def current(base, query):
    """The samples an instant query returns now: only series the store has heard of lately."""
    url = f"{base}/api/v1/query?" + urllib.parse.urlencode({"query": query})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = json.load(r)
    except (OSError, ValueError) as e:
        raise Failed(f"{base}: cannot run the query {query} ({e})")
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or body.get("status") != "success" or not isinstance(data.get("result"), list):
        raise Failed(f"{base}: unexpected answer for {query}: {str(body)[:200]}")
    return data["result"]


def check(base):
    """The problems found, one line each; empty when every check passes."""
    allowed = guard()
    problems = []
    gateway = series(base, '{__name__=~"agentgateway_.+"}')
    if not gateway:
        return ["no gateway metrics in the store: make some calls through the gateway, wait a "
                "minute, and check the collector's log"]
    requests = [s for s in gateway if s["__name__"] == "agentgateway_requests_total"]
    if not requests:
        problems.append("no agentgateway_requests_total series: no call has been counted")
    # Series stay in the store after scraping stops; only a current sample shows it still runs.
    if not current(base, 'agentgateway_requests_total{job="gateway"}'):
        problems.append("no current agentgateway_requests_total sample: the collector has not "
                        "scraped the gateway in the last 5 minutes")
    for s in requests:
        if not s.get("company"):
            problems.append(f"a request series has no company label: {s}")
    extra = {}
    for s in gateway:
        extra.setdefault(s["__name__"], set()).update(k for k in s if k not in ALWAYS and not allowed.fullmatch(k))
    for name, labels in sorted(extra.items()):
        if labels:
            problems.append(f"{name} carries labels the guard does not allow: {', '.join(sorted(labels))}")
    for s in series(base, '{__name__="target_info",job="gateway"}'):
        extra = sorted(k for k in s if k not in ALWAYS | TARGET_INFO)
        if extra:
            problems.append(f"target_info carries labels from the source: {', '.join(extra)}")
    for s in series(base, '{__name__=~".+",job="gateway"}'):
        if not s["__name__"].startswith("agentgateway_") and s["__name__"] not in (
                "target_info", "up", "scrape_duration_seconds", "scrape_samples_scraped",
                "scrape_samples_post_metric_relabeling", "scrape_series_added"):
            problems.append(f"a metric the collector should not keep: {s['__name__']}")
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
    print("PASS the gateway's metrics are in the store, labelled by company, with only allowed labels")
    return 0


if __name__ == "__main__":
    sys.exit(main())
