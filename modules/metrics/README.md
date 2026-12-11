# metrics

The metrics store: Prometheus (`v3.16.0`, pinned by digest) in namespace `metrics`. It takes
metrics over OTLP from the [telemetry](../telemetry/) module's collector and scrapes nothing
itself. Besides the gateway's metrics, it holds the observability components' own health
(the collector and the three stores, each under its own job). Dashboards and alerts read from it
in later layers.

## What it installs

- StatefulSet `prometheus` with one replica and a 10 Gi volume. Stored blocks are kept for 15 days
  or 8 GB, whichever limit is reached first. Only old blocks can be removed to meet them, so the
  write-ahead log and the newest data may grow past the 8 GB for a while; the rest of the volume
  is room for that.
  - Its OTLP receiver is on (`/api/v1/otlp/v1/metrics`). Samples up to 30 minutes out of order are
    accepted, because OTLP senders batch.
  - It runs as a non-root user with a read-only root filesystem and no capabilities, with requests
    and a memory limit, and without a service account token.
- Service `prometheus` (port 9090), inside the cluster only.
- NetworkPolicy `prometheus`: only the telemetry collector reaches it.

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
privileges.

On a cluster, the [telemetry](../telemetry/README.md) module's acceptance check reads this store
and fails unless the gateway's metrics are in it, labelled by company, with no label that names a
user.
