# telemetry

The OpenTelemetry Collector every signal passes through (`otel/opentelemetry-collector-k8s`
`0.166.0`, pinned by digest), in namespace `telemetry`. In this version it carries the gateway's
metrics to the [metrics](../metrics/) store. Traces and logs will use the same collector.

## What it installs

- Deployment `otel-collector` with one replica, so that each gateway pod is scraped once. Its
  configuration is [base/collector.json](base/collector.json): JSON, which the collector reads as
  YAML and the tests read with the standard library.
  - It scrapes the gateway's pods (`gateway.networking.k8s.io/gateway-name=agentgateway-proxy` in
    `agentgateway-system`) on their `metrics` port every 30 seconds. It follows no redirect, and
    keeps only metrics whose names start with `agentgateway_`.
  - One scrape is at most 10 MB, 50,000 samples and 32 labels a series; a larger one is refused
    whole, before any processor runs.
  - **The guard** (`transform/labels`) removes everything that could name a user, whatever the
    source sends, so the number of series does not grow with the number of users (decision 0005):
    - each series keeps only the labels in its list: the labels the gateway's metrics carry, and
      `company`. A user's id, username, email, session or client id is dropped;
    - exemplars are removed;
    - resource attributes (which become the store's `target_info`) keep only the scrape target's
      address, and the instrumentation scope is replaced by a fixed one.

    If the guard fails, the data is dropped rather than sent unguarded.
  - A memory limiter (below the container's 512 Mi limit, with `GOMEMLIMIT`) refuses data before
    the collector runs out of memory. Batches hold at most 8,192 items and are sent at least every
    5 seconds.
  - It sends metrics over OTLP/HTTP to `prometheus.metrics.svc:9090`.
  - It runs as a non-root user with a read-only root filesystem and no capabilities.
- ServiceAccount `otel-collector`, with a Role in `agentgateway-system` to get, list and watch pods
  there. It has no cluster-wide role.
- NetworkPolicy `otel-collector`: no pod reaches the collector. The gateway module's NetworkPolicy
  lets only the collector read the gateway's metrics port.
- AgentgatewayPolicy `metrics-labels` on the gateway: the gateway's request metrics get the label
  `company`, from the token's `company` claim. A call without a valid token, or with no `company`
  claim, is labelled `unknown`. Metrics that are not about a request (the build, connections) have
  no `company`.

When a new gateway version adds a label, the guard drops it until the label is added to the list
in `collector.json` and to `GATEWAY_LABELS` in `tests/telemetry_test.py`. Never add a label that
names a user.

## Values

None.

## Secrets

None.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`tests/telemetry_test.py` checks the following:
- every metrics pipeline runs the memory limiter, then the guard, then batching;
- the guard is exactly the statements above: it keeps `company` and the gateway's labels, drops
  every user label, keeps only the target's resource attributes, and fails closed;
- the scrape limits, no redirects, and the metric-name filter;
- the gateway adds only `company`;
- the collector scrapes only the gateway's metrics port, and sends only to the metrics store;
- the collector's role covers only reading pods in the gateway's namespace;
- the network policies of the collector, the gateway and the store;
- the rendered ConfigMap is the file the tests read.

The pipeline was checked at the pinned versions outside a cluster:
- a gateway with this label setting counted a signed token's call as `company="acme"`, and a call
  without the claim or without a valid token as `unknown`;
- the collector with this configuration delivered the gateway's series to the pinned store with
  every gateway label kept;
- a source that sent user labels on its series, on `target_info` and in its scope, an exemplar
  naming a user, a metric of another name and a redirect left none of that in the store; the
  redirect was refused.

### Acceptance check

Against a cluster, after some calls through the gateway (its own acceptance check makes some):

```bash
kubectl -n metrics port-forward statefulset/prometheus 9090:9090 &
python modules/telemetry/tests/acceptance.py --prometheus http://127.0.0.1:9090
```

It fails unless the gateway's request metrics are in the store, with a sample from the last 5
minutes, each with a `company` label, and
no series carries a label the guard does not allow, a `target_info` label from the source, or a
metric of another name. `tests/telemetry_acceptance_test.py` runs it against a fake store. The
collector's own log names any scrape or export that fails:

```bash
kubectl -n telemetry logs deployment/otel-collector
```
