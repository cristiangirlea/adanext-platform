#!/usr/bin/env python3
"""The ratelimit module's acceptance check: the shared count is up, reaches its store, holds the
limits from the settings, and is asked by the gateway.

Run it against an installed platform with the gateway and ratelimit modules, after at least one
call through the gateway (the gateway's acceptance check makes several):

  kubectl -n ratelimit port-forward deployment/ratelimit 8080:8080 9090:9090

then, in another terminal:

  python modules/ratelimit/tests/acceptance.py [--url http://127.0.0.1:8080] [--metrics http://127.0.0.1:9090]

It checks that:
- the service's health check answers OK, which it does only while its store answers;
- the limits it loaded for a user and for a company are the settings' (requests a second x 60 +
  burst, a minute), read from --user-per-minute and --company-per-minute, else [limits] in
  config/platform.local.toml;
- it has answered the gateway at least once.

The limits are read by asking for a count under the key `_acceptance`, which no user or company can
have, so the check spends nobody's allowance. RATELIMIT_URL and RATELIMIT_METRICS_URL also set the
addresses. Standard library only. Exit 0 when every check passes.
"""
import argparse
import http.client
import json
import math
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
PROBE = "_acceptance"
ANSWERS = re.compile(r'^ratelimit_service_response_time_seconds_count\{[^}]*grpc_method="ShouldRateLimit"[^}]*\} (\S+)$',
                     re.M)


def read(url, body=None):
    """(status, text), or (None, why) when nothing answered."""
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except (OSError, ValueError, http.client.HTTPException) as e:
        return None, f"no answer ({type(e).__name__})"


def limits_from(args):
    """The expected per-minute limits: each from its flag, else computed from [limits]."""
    path = os.path.join(ROOT, "config", "platform.local.toml")
    try:
        with open(path, "rb") as f:
            limits = tomllib.load(f).get("limits", {})
    except (OSError, tomllib.TOMLDecodeError):
        limits = {}
    if not isinstance(limits, dict):
        limits = {}
    found = {}
    for who in ("user", "company"):
        value = getattr(args, f"{who}_per_minute")
        if value is None:
            rate, burst = limits.get(f"{who}_requests_per_second"), limits.get(f"{who}_burst")
            if all(isinstance(v, int) and not isinstance(v, bool) for v in (rate, burst)):
                value = rate * 60 + burst
        if value is None:
            sys.exit(f"no {who} limit: pass --{who}-per-minute or set [limits] in {path}")
        found[who] = value
    return found


def loaded_limit(url, key):
    """The limit the service applies to `key`, as {"requestsPerUnit", "unit"}, or why not."""
    status, text = read(url + "/json", {"domain": "mcp", "descriptors": [{"entries": [{"key": key, "value": PROBE}]}]})
    if status != 200:
        return None, f"HTTP {status}: {text[:120]}"
    try:
        status = json.loads(text)["statuses"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        status = None
    if not isinstance(status, dict):
        return None, f"unreadable answer: {text[:120]}"
    limit = status.get("currentLimit")
    return limit, "" if limit else f"no limit for {key}"


def answers(text):
    """How many checks the service has answered over gRPC, or None when a count is not a number."""
    total = 0.0
    for value in ANSWERS.findall(text):
        try:
            n = float(value)
        except ValueError:
            return None
        if not math.isfinite(n) or n < 0:
            return None
        total += n
    return total if math.isfinite(total) else None


def check(url, metrics, expected, out=print):
    results = []

    def report(name, ok, detail=""):
        results.append(bool(ok))
        out(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}".rstrip())

    status, text = read(url + "/healthcheck")
    report("health check answers OK (the service and its store are up)", status == 200 and text.strip() == "OK",
           f"{status} {text.strip()[:80]}")
    for who, per_minute in expected.items():
        limit, why = loaded_limit(url, who)
        want = {"requestsPerUnit": per_minute, "unit": "MINUTE"}
        report(f"the {who} limit is the settings' ({per_minute} a minute)", limit == want, why or json.dumps(limit))
    status, text = read(metrics + "/metrics")
    count = answers(text) if status == 200 else None
    if status != 200:
        detail = f"metrics: {status} {text[:80]}"
    else:
        detail = "unreadable answer count" if count is None else f"{int(count)} answers"
    report("it has answered the gateway", bool(count), detail)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--url", default=os.environ.get("RATELIMIT_URL", "http://127.0.0.1:8080"))
    ap.add_argument("--metrics", default=os.environ.get("RATELIMIT_METRICS_URL", "http://127.0.0.1:9090"))
    ap.add_argument("--user-per-minute", type=int)
    ap.add_argument("--company-per-minute", type=int)
    args = ap.parse_args(argv)
    results = check(args.url.rstrip("/"), args.metrics.rstrip("/"), limits_from(args))
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
