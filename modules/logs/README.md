# logs

The log store: Loki (`3.7.11`, pinned by digest) in namespace `logs`. It takes the gateway's access
logs over OTLP from the [telemetry](../telemetry/) module's collector, which has already removed
secrets from them. Dashboards read from it in a later layer.

## What it installs

- StatefulSet `loki` with one replica and a 10 Gi volume, running as one process that receives,
  stores, compacts and answers queries. Its configuration is
  [base/loki-config.yaml](base/loki-config.yaml).
  - Logs are kept for 7 days; the compactor deletes older ones.
  - Loki has no size limit of its own. In `base` the volume is the limit, where the storage class
    enforces the claim's size. k3d's default `local-path` class does not, so the `local` profile
    limits what Loki takes in instead: 12,583 bytes a second (lines with their fields), with a
    4 MiB burst that holds one collector batch of logs (at most 3 MiB). Lines stay on disk for the 7 days, plus at most 2 hours in the WAL
    before they are written as chunks and 2 hours past retention before they are deleted (both
    set in the configuration): at most about 7.3 GiB even uncompressed, which leaves a fifth of the
    volume for the index and caches. This holds while the compactor runs: it is what deletes old
    chunks, so a compactor that fails lets the volume grow by about 1 GiB a day; its errors are in
    the pod's log. Lines past the limit are refused with 429; the collector retries and then drops
    them. That is about 12 access log lines a second, enough for one
    machine.
  - One tenant, without authentication: inside the cluster only the collector may reach it.
  - Usage reporting to the project that makes Loki is off.
  - It runs as a non-root user with a read-only root filesystem and no capabilities, with requests
    and a memory limit, and without a service account token. Everything it writes is under
    `/loki`, the volume.
- Service `loki`, inside the cluster only:
  - 3100, Loki's own port: OTLP writes, the query API, and the routes that run the store (flush,
    stop, its configuration).
  - 3102, the query port: a small proxy in the pod (`base/loki-query.conf`, nginx, non-root,
    read-only) that passes only Loki's read API, GET (and HEAD) only, and refuses everything else,
    including paths with escapes or dot segments. Readers use this one, so nothing they send
    changes the store. Live tailing is not passed: Grafana's Explore shows logs, but not as they
    arrive.
- NetworkPolicy `loki`: the telemetry collector reaches 3100; the dashboards module's Grafana
  reaches 3102 only. Without the dashboards module, the query API is reached through
  `kubectl port-forward`. Loki itself reaches nothing: it needs no other service, so any
  connection it opens is refused (decision 0018).

Each line keeps the gateway's attributes as structured metadata, with `.` written as `_`
(`url.path` is `url_path`); `service_name` is the stream label. `company` is structured metadata, so
the number of streams does not grow with the number of companies.

Logs from all companies share one store, for operators only; each line carries `company`. Letting a
company read its own logs needs isolation per company first. Users may appear in logs (decision
0005); secrets may not.

## Values

None.

## Secrets

None.

## Profiles

- `local`: as in `base`, with the intake limit above, since k3d's storage does not hold the
  volume's size.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`tests/telemetry_test.py` renders this module and checks the retention, the compactor, the disabled
usage report, the volume, the whole network policy and the workload it selects, that nothing is
exposed outside the cluster, and that the image is pinned and runs without privileges.

On a cluster, the store's own acceptance check reads what the running store does:

```bash
kubectl -n logs port-forward statefulset/loki 3100:3100 &
python modules/logs/tests/store_acceptance.py --loki http://127.0.0.1:3100
```

It fails unless the store is ready, its live configuration keeps seven days with the compactor
applying it, has the `local` profile's intake limit and the WAL and deletion delays the limit is
computed from, reports nothing home and keeps the paths it writes (chunks, rules, WAL, index,
cache, compactor) under `/loki`, and a query without a tenant is answered. `tests/logs_store_acceptance_test.py` runs it against a fake store; against the pinned
store it passed on the `local` profile and failed on one with a day's retention, usage reporting on
and tenants required.

The network policy needs a cluster whose network enforces policies. A pod in any namespace other
than `telemetry` must not reach the store; this one-off pod should time out:

```bash
kubectl -n default run loki-probe --rm -i --restart=Never --image=busybox:1.37@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec -- wget -T 5 -qO- http://loki.logs.svc:3100/ready
```

The check of the whole log path, from the gateway through the collector to this store, is in the
[telemetry](../telemetry/) module.

This configuration was checked at the pinned version outside a cluster, read-only and as the
image's user: Loki started and stored the gateway's access log lines through the pinned collector,
each with `company`.
