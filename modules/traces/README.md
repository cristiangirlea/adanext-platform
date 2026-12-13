# traces

The trace store: Tempo (`3.1.2`, pinned by digest) in namespace `traces`. It takes traces over OTLP
from the [telemetry](../telemetry/) module's collector, which has already removed secrets from
them. Dashboards read from it in a later layer.

## What it installs

- StatefulSet `tempo` with one replica and a 10 Gi volume, running as one process that receives,
  stores, compacts and answers queries. Its configuration is
  [base/tempo-config.yaml](base/tempo-config.yaml).
  - Traces are kept for 72 hours. Retention is planned by Tempo's scheduler and carried out by its
    worker, and both are set. The times that decide how long a span stays on the volume are set in
    the configuration rather than left to defaults: the live store writes a span to its current
    block within 35 seconds, cuts the block after 5 minutes, and deletes its files at most 27.5
    minutes after the block ends (20 minutes, a 5-minute check, 2.5 minutes of grace); compaction
    merges blocks of one hour; a block is marked an hour at most after its end passes the
    retention, and deleted an hour after that, as are blocks that compaction replaced. The store
    check fails on a retention override or an override file, which the worker would use instead.
  - Tempo has no size limit of its own: the volume is the limit, and only where the storage class
    enforces the claim's size. k3d's default `local-path` class does not, so the `local` profile
    limits what Tempo takes in instead (below).
  - The trace store depends on its worker and its live store's cleanup: if either stops or falls
    behind, blocks stay past the times above and use grows past the limit: a block that cannot be
    written to storage is never deleted from the live store, and a retention pass waits for the
    last one; if retention stops, nothing old is deleted and the volume fills. The `local`
    limit is computed for a store that runs as configured; only storage that holds the claim's size
    stops a store that does not.
  - Usage reporting to the project that makes Tempo is off.
  - It accepts OTLP over gRPC only, at most 4 MiB a message.
  - It runs as a non-root user with a read-only root filesystem and no capabilities, with requests
    and a memory limit, and without a service account token. Everything it writes is under
    `/var/tempo`, the volume.
  - A sidecar, `volume-metrics` (node_exporter `v1.13.1`, pinned by digest), reports the free and
    total space of the filesystem under the volume on port 9100, since Tempo reports no use of it.
    It mounts the volume read-only, reads only that mount, and runs locked down like Tempo.
- Service `tempo`: OTLP (4317), the query API (3200), an internal listener (3101) with only the
  store's own metrics, readiness and profiles, and the volume's metrics (9100), inside the cluster
  only.
- NetworkPolicy `tempo`: only the telemetry collector reaches it: on 4317 to send spans, and on
  3101 and 9100 to read the store's own metrics and its volume's for its health jobs. Only the
  dashboards module's Grafana reaches the query API (3200); without it, people reach it through
  `kubectl port-forward`. Tempo itself reaches nothing: its parts talk over the pod's loopback, so
  any connection it opens is refused (decision 0018).

Traces from all companies share one store, for operators only; each call's span carries `company`.
Letting a company read its own traces needs isolation per company first (see the telemetry module's
README). Users may appear in traces (decision 0005); secrets may not.

## Values

None.

## Secrets

None.

## Profiles

- `local`: as in `base`, with a limit on what Tempo takes in: 7,500 bytes a second with a burst of
  4 MiB (one message, the most it accepts), and at most two compaction levels. Spans past the limit
  are refused; the telemetry collector retries, then drops them. The limit is computed from the
  configuration's times. What Tempo takes in is held at most 1.25 times over on disk (measured at
  the pinned versions: 0.34 for the gateway's smallest spans, a refused request; 1.02 for spans of
  incompressible text). It is held twice in the live store, its
  write-ahead log and the completed block, for at most 35 minutes 10 seconds: 35 seconds to reach
  a block, the 5-minute block, 2 minutes of slack on its end, then 27.5 minutes to delete it. In
  storage it is held once, plus once for each compaction level it may pass, for at most 76 hours 7
  minutes 40 seconds: an hour's compaction window, the block's end, the retention, and the hourly
  marking, the hour's wait and the hourly deletion. Each block also costs at most 128 KiB of its
  own (a 100 KiB bloom filter shard and five small files), one block per 5 minutes in each copy
  (blocks are never cut earlier by size: 50 MiB is over four times what 5 minutes can take in,
  and the write-ahead log was measured at 1.21 times it). Each restart cuts a block early and
  starts a fresh burst; ten restarts within the 76 hours are budgeted.
  That is about 8.4 GB, within four fifths of the 10 Gi volume. The factor holds for the gateway's
  spans, the only ones the collector takes: each trace stores its own copy of the six resource
  attributes the gateway shares across a batch, a few bytes next to a span of hundreds. Senders
  that share many attributes across many tiny traces could exceed it.
  A render test checks the arithmetic against the configuration and the profile. If the gateway's
  traffic needs more, lower its sampling (the telemetry module's policy) or the retention, or use a
  storage class that holds the claim's size.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`tests/telemetry_test.py` renders this module and checks the retention, the disabled usage report,
the volume, the local limit against the volume, that a collector batch fits the burst and the
message limit, the network policy, that nothing is exposed outside the cluster, and that the image
is pinned and runs without privileges.

`tests/store_acceptance.py` checks a running store: it is ready, the retention and the times the
limit is computed from are in effect and not overridden, usage reporting is off, every path it writes is under the
volume, the local limits are in effect, and it has one tenant. It only reads:

In one terminal, left running:

```bash
kubectl -n traces port-forward statefulset/tempo 3200:3200
```

Once it prints `Forwarding from`, in another:

```bash
python modules/traces/tests/store_acceptance.py --tempo http://127.0.0.1:3200
```

`tests/traces_store_acceptance_test.py` runs it against a fake store.

This configuration was checked at the pinned version outside a cluster, read-only and as the
image's user: Tempo started, reported 72 hours at both retention settings, stored the gateway's
traces through the pinned collector, and found them by `company`. The acceptance check for the whole
trace path is in the telemetry module.
