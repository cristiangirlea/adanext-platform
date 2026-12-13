#!/usr/bin/env python3
"""The alerts module's acceptance check: alerts reach Alertmanager from the metrics store, and a
test alert reaches the user's receiver.

Run it against an installed platform with the metrics and alerts modules, a few minutes after
both start:

  kubectl -n alerts port-forward statefulset/alertmanager 9093:9093

then, in another terminal:

  python modules/alerts/tests/acceptance.py [--alertmanager http://127.0.0.1:9093] [--wait 30]

It checks that:
- the Watchdog alert is active, so the metrics store evaluates the rules and reaches Alertmanager;
- a test alert it sends (`AlertPathTest`, severity `none`) is neither silenced nor inhibited, and
  is sent on: Alertmanager routes it to a receiver of its own, `acceptance`, at the user's address,
  and has sent at least one request there and none failed.

Only one test alert is in flight at a time, so the receiver's counts are this run's: the check
refuses to start while an earlier run's test alert is there, and fails if another run's test alert
appeared before it read its counts (two runs started together). A test alert stays for 4 minutes:
longer than any run's wait (at most 2 minutes) plus its route's retries (1 minute), so an overlapping
run's alert is always still there to see. Start a new run after that. The receiver gets the test alert once, no resolution. ALERTMANAGER_URL also sets the address.
Standard library only. Exit 0 when every check passes.
"""
import argparse
import datetime
import http.client
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid

# The test alert's route sends at once; the check waits at least this long, for a slow receiver.
MIN_WAIT = 15
MAX_WAIT = 120
RECEIVER = "acceptance"
# Longer than the longest wait plus the route's group interval (1 minute), which bounds a
# request's retries: every run that overlaps this one still sees its alert.
LIFETIME = datetime.timedelta(seconds=MAX_WAIT) + datetime.timedelta(minutes=2)


class Failed(Exception):
    pass


def request(base, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise Failed(f"{base}{path}: cannot read it ({type(e).__name__})")


# Per request: a failed request is retried, and only counted as a failed notification once
# Alertmanager gives up, minutes later.
SENT = "alertmanager_notification_requests_total"
FAILED = "alertmanager_notification_requests_failed_total"


def counts(base):
    """Alertmanager's requests to the test alert's receiver, sent and failed so far."""
    text = request(base, "/metrics").decode("utf-8", "replace")
    found = {}
    for name in (SENT, FAILED):
        values = [float(m.group(1)) for m in re.finditer(
            rf'^{name}\{{(?=[^}}]*integration="webhook")(?=[^}}]*receiver_name="{RECEIVER}")[^}}]*\}} (\S+)$',
            text, re.M)]
        if not values:
            raise Failed(f"{base}/metrics: no {name} for receiver {RECEIVER} (is the alerts module's "
                         "configuration installed, with receiver-name-in-metrics?)")
        found[name] = sum(values)
    return found[SENT], found[FAILED]


def alerts(base, alertname):
    """The alerts with this name that have not ended, in every state (active, silenced, inhibited,
    not yet processed)."""
    query = urllib.parse.urlencode({"filter": f'alertname="{alertname}"'})
    try:
        alerts = json.loads(request(base, f"/api/v2/alerts?{query}"))
    except ValueError:
        raise Failed(f"{base}/api/v2/alerts: not JSON")
    if not isinstance(alerts, list):
        raise Failed(f"{base}/api/v2/alerts: unexpected answer")
    return [a for a in alerts if isinstance(a, dict) and a.get("labels", {}).get("alertname") == alertname]


def state(alert):
    return (alert.get("status") or {}).get("state")


def check(base, wait, now=None, sleep=None):
    """The problems found, one line each; empty when every check passes."""
    problems = []
    if not [a for a in alerts(base, "Watchdog") if state(a) == "active"]:
        problems.append("no active Watchdog alert: the metrics store does not load the alerts module's "
                        "rules, or cannot reach Alertmanager (see its log and the rules-alerts ConfigMap)")
    earlier = alerts(base, "AlertPathTest")
    if earlier:
        until = max(str(a.get("endsAt")) for a in earlier)
        return problems + [f"an earlier run's test alert is in flight until {until}: run the check again after that"]
    sent, failed = counts(base)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    ends = (now + LIFETIME).isoformat().replace("+00:00", "Z")
    run = uuid.uuid4().hex[:12]
    request(base, "/api/v2/alerts", [{
        # Alerts are grouped by alertname and job: a job of its own makes this run's alert a new
        # group, sent at once.
        "labels": {"alertname": "AlertPathTest", "severity": "none", "job": f"alerts-acceptance-{run}", "run": run},
        "annotations": {"summary": "A test alert from the alerts module's acceptance check.",
                        "description": "Sent to check that alerts reach this receiver; it ends within minutes."},
        "endsAt": ends}])
    (sleep or time.sleep)(wait)
    sent_after, failed_after = counts(base)
    # Read after the counts: any other run whose requests they may hold is still listed then.
    # Read after the wait: a new alert is "unprocessed" until Alertmanager has matched its silences.
    found = alerts(base, "AlertPathTest")
    others = [a for a in found if a.get("labels", {}).get("run") != run]
    if others:
        until = max(str(a.get("endsAt")) for a in others)
        return problems + [f"another run's test alert arrived during this run, so the counts may be its: "
                           f"run the check again after {until}"]
    mine = [a for a in found if a.get("labels", {}).get("run") == run]
    if not mine:
        problems.append("the test alert is not in Alertmanager after sending it")
    elif state(mine[0]) == "suppressed":
        problems.append("the test alert is silenced or inhibited: lift the silence or inhibition, then run the check again")
    elif state(mine[0]) != "active":
        problems.append(f"the test alert is {state(mine[0])!r} after {wait}s, not active")
    if failed_after > failed:
        problems.append(f"{int(failed_after - failed)} request(s) to your receiver failed: Alertmanager's log "
                        "says why (is the Secret alertmanager-receiver's url right?)")
    elif sent_after <= sent and not problems:
        problems.append(f"no request sent to your receiver within {wait}s of the test alert")
    return problems


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    p.add_argument("--alertmanager", default=os.environ.get("ALERTMANAGER_URL", "http://127.0.0.1:9093"))
    p.add_argument("--wait", type=int, default=30,
                   help=f"seconds to wait for the test alert's notification ({MIN_WAIT} to {MAX_WAIT})")
    args = p.parse_args(argv)
    if not MIN_WAIT <= args.wait <= MAX_WAIT:
        print(f"FAIL --wait must be from {MIN_WAIT} to {MAX_WAIT} seconds", file=sys.stderr)
        return 1
    try:
        problems = check(args.alertmanager.rstrip("/"), args.wait)
    except Failed as e:
        problems = [str(e)]
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if problems:
        return 1
    print("PASS the Watchdog is active, and a test alert reached your receiver with no failed request")
    return 0


if __name__ == "__main__":
    sys.exit(main())
