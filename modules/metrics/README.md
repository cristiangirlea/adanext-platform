# metrics

The metrics store: Prometheus (`v3.16.0`, pinned by digest) in namespace `metrics`. It takes
metrics over OTLP from the [telemetry](../telemetry/) module's collectors and scrapes nothing
itself. Besides the gateway's metrics, it holds the observability components' own health
(the collector and the three stores, each under its own job). It evaluates the platform's
alerting rules and sends the alerts to the [alerts](../alerts/) module's Alertmanager.

## What it installs

- StatefulSet `prometheus` with one replica and a 10 Gi volume. Stored blocks are kept for 15 days
  or 8 GB, whichever limit is reached first. Only old blocks can be removed to meet them, so the
  write-ahead log and the newest data may grow past the 8 GB for a while; the rest of the volume
  is room for that.
  - Its OTLP receiver is on (`/api/v1/otlp/v1/metrics`). Samples up to 30 minutes out of order are
    accepted, because OTLP senders batch.
  - It runs as a non-root user with a read-only root filesystem and no capabilities, with requests
    and a memory limit, and without a service account token.
  - It evaluates every rule file in `/etc/prometheus-rules/` once a minute and reloads them when
    they change, without a restart. Each module with rules ships them in a ConfigMap
    `rules-<module>` in this namespace; the StatefulSet projects each one it knows of, all
    optional: `rules-access`, `rules-alerts` and `rules-telemetry` ([decision 0013](../../docs/decisions/0013-alerting-rules-in-the-metrics-store.md)).
    A module that adds rules adds its ConfigMap's name to that list in the same change.
  - It sends alerts to Alertmanager at `alertmanager.alerts.svc:9093`, found by name: no role
    needed, and no target while the alerts module is not installed.
- Service `prometheus` (port 9090), inside the cluster only.
- NetworkPolicy `prometheus`: only the telemetry collectors and the dashboards module's Grafana
  reach it. It reaches only the cluster's DNS and the alerts module's Alertmanager (9093); any
  other connection it opens is refused (decision 0018).

Another store that accepts OTLP can take its place later: the collector reaches it by the Service
name `prometheus.metrics.svc`.

## Values

None.

## Secrets

None.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`make render` builds it. `tests/telemetry_test.py` checks the retention limits, the NetworkPolicy,
that nothing is exposed outside the cluster, and that every image is pinned and runs without
privileges. `tests/alerts_test.py` checks that it loads every module's rules ConfigMap and finds
Alertmanager by its Service.

On a cluster, the [telemetry](../telemetry/README.md) module's acceptance check reads this store
and fails unless the gateway's metrics are in it, labelled by company, with no label that names a
user.
