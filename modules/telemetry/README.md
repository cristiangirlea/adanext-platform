# telemetry

The OpenTelemetry Collector every signal passes through (`otel/opentelemetry-collector-k8s`
`0.166.0`, pinned by digest), in namespace `telemetry`. In this version it carries the gateway's
metrics to the [metrics](../metrics/) store and its traces to the [traces](../traces/) store. Logs
will use the same collector.

## What it installs

- Deployment `otel-collector` with one replica, so that each gateway pod is scraped once. While it
  restarts, the traces sent in that moment are lost. Its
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
  - It receives the gateway's traces over OTLP/gRPC on port 4317, at most 4 MiB a message.
  - **The trace guard** (`transform/secrets`) removes what could hold a secret, whatever the
    gateway sends. Users may appear in traces (decision 0005); secrets may not:
    - `url.query` is removed from spans and the resource, and the query string is cut from
      `http.path`, `url.full`, `mcp.resource.uri` and the span's name. The gateway records the
      query, and a client may put a token in it;
    - span, event and resource attributes whose key looks like a credential (authorization,
      cookie, password, secret, API key, credential, bearer, or a key ending in `token` in any
      case, such as `accessToken`) are removed. The gateway's token counts
      (`gen_ai.usage.*_tokens`) stay;
    - any span, event or resource value holding a token in the JWT form is replaced by
      `[redacted]`;
    - the instrumentation scope is replaced by a fixed one.

    If the guard fails, the traces are dropped rather than sent unguarded.
  - It sends traces over OTLP/gRPC to `tempo.traces.svc:4317`. Inside the cluster this traffic is
    plain gRPC; the network policies limit who may send and receive it.
  - It runs as a non-root user with a read-only root filesystem and no capabilities.
- ServiceAccount `otel-collector`, with a Role in `agentgateway-system` to get, list and watch pods
  there. It has no cluster-wide role.
- Service `otel-collector` (4317), inside the cluster only.
- NetworkPolicy `otel-collector`: only the gateway's pods reach the collector, and only on 4317.
  The gateway module's NetworkPolicy lets only the collector read the gateway's metrics port.
- AgentgatewayPolicy `telemetry` on the gateway:
  - metrics: the gateway's request metrics get the label `company`, from the token's `company`
    claim. A call without a valid token, or with no `company` claim, is labelled `unknown`. Metrics
    that are not about a request (the build, connections) have no `company`;
  - traces: a tenth of new calls are traced, and every call whose caller sends a sampled trace
    context. A caller that asks not to be traced is not. Each call's span gets `company` the same
    way, `unknown` without one. Spans go over gRPC to the collector.

    The gateway's spans for its own upstream requests, in the same trace, carry no `company`: at
    the pinned version it sends them without the attributes this policy adds. A search by
    `company` finds the traces through their call spans. The gateway keeps a caller's trace id,
    so calls from two companies can share one trace: the store is for operators only. Letting a
    company read its own traces needs isolation per company first; allowing a whole trace because
    one of its spans names the company would show other companies' spans.
- ReferenceGrant `gateway-telemetry`: lets the gateway's policy name the collector's Service, for
  controllers set to require a grant for references from policies to another namespace.

When a new gateway version adds a label, the guard drops it until the label is added to the list
in `collector.json` and to `GATEWAY_LABELS` in `tests/telemetry_test.py`. Never add a label that
names a user.

## Values

None.

## Secrets

None.

## Profiles

- `local`: every call is traced, including one whose caller sent a trace context marked not
  sampled, so one test call shows up in the store.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`tests/telemetry_test.py` checks the following:
- every metrics pipeline runs the memory limiter, then the guard, then batching;
- the guard is exactly the statements above: it keeps `company` and the gateway's labels, drops
  every user label, keeps only the target's resource attributes, and fails closed;
- the scrape limits, no redirects, and the metric-name filter;
- every traces pipeline runs the memory limiter, then the trace guard, then batching; the guard is
  exactly its statements, removes every credential-like key in the test's list and keeps the
  gateway's own keys, redacts token-like values and cuts query strings;
- traces come in only over OTLP/gRPC and go only to the trace store;
- the gateway adds only `company`, sends traces to the collector over gRPC, samples a tenth of new
  calls (every call on `local`), and follows the caller's choice;
- the collector scrapes only the gateway's metrics port, and sends only to the metrics store;
- the collector's role covers only reading pods in the gateway's namespace;
- the network policies of the collector, the gateway and both stores, and the reference grant;
- the rendered ConfigMap is the file the tests read.

The pipeline was checked at the pinned versions outside a cluster:
- a gateway with this label setting counted a signed token's call as `company="acme"`, and a call
  without the claim or without a valid token as `unknown`;
- the collector with this configuration delivered the gateway's series to the pinned store with
  every gateway label kept;
- a source that sent user labels on its series, on `target_info` and in its scope, an exemplar
  naming a user, a metric of another name and a redirect left none of that in the store; the
  redirect was refused;
- a gateway with this tracing setting sent each call's span with `company` (`acme`, or `unknown`
  for a call without the claim or without a valid token) through the collector with this
  configuration to the pinned trace store, which found the traces by `company`. A bearer token
  placed in the query string, which reached the collector in `url.query` and in the upstream
  span's `http.path`, was in none of the stored traces, nor was an API key in a query string.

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

For traces, within 15 minutes of some calls:

```bash
kubectl -n traces port-forward statefulset/tempo 3200:3200 &
python modules/telemetry/tests/traces_acceptance.py --tempo http://127.0.0.1:3200
```

It reads the newest 20 gateway traces and fails unless there is at least one, each call's span has
`company`, no span keeps `url.query`, a query string in its name, `http.path`, `url.full` or
`mcp.resource.uri`, a credential-like key or a token-like value, the resource has none of those
either, and the scope is the guard's. It reads the guard's
patterns from `collector.json`. `tests/telemetry_traces_acceptance_test.py` runs it against a fake
store; against the pinned store it passed on guarded traces and failed on one sent around the
guard.
