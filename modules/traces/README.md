# traces

The trace store: Tempo (`3.1.2`, pinned by digest) in namespace `traces`. It takes traces over OTLP
from the [telemetry](../telemetry/) module's collector, which has already removed secrets from
them. Dashboards read from it in a later layer.

## What it installs

- StatefulSet `tempo` with one replica and a 10 Gi volume, running as one process that receives,
  stores, compacts and answers queries. Its configuration is
  [base/tempo-config.yaml](base/tempo-config.yaml).
  - Traces are kept for 72 hours. Retention is planned by Tempo's scheduler and carried out by its
    worker, and both are set.
  - Tempo has no size limit of its own: the volume is the limit, and only where the storage class
    enforces the claim's size. k3d's default `local-path` class does not: there the traces may
    grow past 10 Gi on the node's disk, held only by the 72-hour retention (which the worker
    applies) at the sampling rate (every call on `local`). If traffic fills the volume, lower the gateway's sampling (the
    telemetry module's policy) or the retention.
  - Usage reporting to the project that makes Tempo is off.
  - It accepts OTLP over gRPC only, at most 4 MiB a message.
  - It runs as a non-root user with a read-only root filesystem and no capabilities, with requests
    and a memory limit, and without a service account token. Everything it writes is under
    `/var/tempo`, the volume.
- Service `tempo`: OTLP (4317) and the query API (3200), inside the cluster only.
- NetworkPolicy `tempo`: only the telemetry collector reaches it, and only on 4317. The query API
  is reached through `kubectl port-forward` until a dashboard module comes.

Traces from all companies share one store, for operators only; each call's span carries `company`.
Letting a company read its own traces needs isolation per company first (see the telemetry module's
README). Users may appear in traces (decision 0005); secrets may not.

## Values

None.

## Secrets

None.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`tests/telemetry_test.py` renders this module and checks the retention, the disabled usage report,
the volume, the network policy, that nothing is exposed outside the cluster, and that the image is
pinned and runs without privileges.

This configuration was checked at the pinned version outside a cluster, read-only and as the
image's user: Tempo started, reported 72 hours at both retention settings, stored the gateway's
traces through the pinned collector, and found them by `company`. The acceptance check for the whole
trace path is in the telemetry module.
