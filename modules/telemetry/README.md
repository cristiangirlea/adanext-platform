# telemetry

The OpenTelemetry Collector every signal passes through (`otel/opentelemetry-collector-k8s`
`0.166.0`, pinned by digest), in namespace `telemetry`. In this version it carries the gateway's
metrics to the [metrics](../metrics/) store, its traces to the [traces](../traces/) store and its
access logs to the [logs](../logs/) store.

It needs the gateway and the three stores. Settings written before the log store existed must add
`logs` to `modules.enabled`; `platformctl` refuses `telemetry` without it.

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
    - exemplars are removed (a summary has none, so this step skips it; the others apply);
    - resource attributes (which become the store's `target_info`) keep only the scrape target's
      address, and the instrumentation scope is replaced by a fixed one.

    If the guard fails, the data is dropped rather than sent unguarded.
  - **Health metrics.** A second scrape receiver (`prometheus/health`) reads the observability
    components' own metrics every 30 seconds, each under its own job, so alerts and dashboards can
    tell whether the platform itself is working:
    - `collector`: the collector's own metrics (received, refused, sent, failed, queue sizes,
      uptime and memory), which it serves on `127.0.0.1:8888` only;
    - `metrics-store`, `log-store` and `trace-store`: the stores' own metrics, found by their
      Services' DNS names (`prometheus.metrics.svc:9090`, `loki.logs.svc:3100`,
      `tempo.traces.svc:3101`, the trace store's internal listener, which has no query API).
      Discovery by name needs no role. This module needs the three stores; until a store's Service
      exists, its name does not resolve, so there is no target, no series and no error. Once the
      Service exists, a store that is not ready or stops answering is scraped as `up 0`;
    - `trace-store-volume`: the free and total space of the filesystem under the trace store's
      volume (`tempo.traces.svc:9100`), from a sidecar in the trace store's pod that reads only that
      mount, read-only; the store itself reports no use of its volume;
    - `identity` and `identity-database`: each replica of the identity module's Keycloak (its
      management port, `keycloak-metrics.keycloak.svc:9000`) and each instance of its PostgreSQL
      (`keycloak-db-metrics.keycloak.svc:9187`, served by the operator's instance manager). Those
      Services are headless and list ready pods only, so each ready replica is scraped (not one at
      random) and a replica that is not ready drops out. Keycloak's requests are counted by route
      (a template such as `/realms/{realm}/...`, or `NOT_FOUND` for a path no route matched),
      method (`UNKNOWN` for a made-up one) and status, so a realm's name or a path a caller chose
      never becomes a label value; the acceptance check fails on a route that is neither. The
      gateway needs the identity module, so these jobs always have targets.
    - `ratelimit`: each ready replica of the ratelimit module's service
      (`ratelimit-metrics.ratelimit.svc:9090`, headless): how long its answers to the gateway and
      its store's commands take, and the store connections it lost. A replica whose store does not
      answer fails its health check and drops out. Its counts per user or company are not exported,
      so no user or company becomes a label. The gateway needs the ratelimit module, so this job
      always has a target once the service is ready.
    - `access`: each replica of the access module's service, ready or not
      (`access-metrics.access.svc:9090`, headless): the free and total space of its audit volume and
      whether it can save records and, once set up, when its copies outside the cluster were complete. Without that module the job has no target.

    Each job keeps only the metric families written out in its allow-list (in `collector.json`):
    the component's health, never a prefix that would let a new metric in unseen, and none with
    request routes, queries or client details. These metrics never pass the gateway's label
    guard, and the gateway's metrics never pass this receiver. Their own guard (`transform/health`)
    keeps only the scrape target's address in the resource, replaces the scope, keeps only the
    label keys the acceptance check lists for its job (a build, an exporter, a reason, the store's
    one tenant; for `identity` only Keycloak's route, method, status and pool; for
    `identity-database` only the cluster, a database's name and which WAL value a series is; for
    `ratelimit` only the gRPC method and the store's pool) and
    removes exemplars. If it fails, the scrape is dropped. The same limits as the gateway's
    scrape apply, with at most 20,000 samples.

    A stopped collector stops these series, its own included: `ComponentMissing` then fires for
    it through the metrics store and Alertmanager, which still run. An outage of the metrics store
    or Alertmanager cannot report itself; the [alerts](../alerts/) module's Watchdog, watched from
    outside the platform, covers that.

  - A memory limiter (below the container's 512 Mi limit, with `GOMEMLIMIT`) refuses data before
    the collector runs out of memory. Metric batches hold at most 8,192 items and are sent at
    least every 5 seconds; traces and logs are batched by their encoded size (below).
  - It sends metrics over OTLP/HTTP to `prometheus.metrics.svc:9090`.
  - It receives the gateway's traces over OTLP/gRPC on port 4317, at most 4 MiB a message.
  - **The trace guard** (`transform/secrets`) removes what could hold a secret, whatever the
    gateway sends. Users may appear in traces (decision 0005); secrets may not:
    - nested maps and lists in span, event and resource attributes are first flattened into
      dotted keys (`headers.authorization`, `token.0`), so the rules below reach every value;
    - `url.query` is removed from spans and the resource with anything below it, and the query
      string is cut from `url.path`, `http.path`, `url.full`, `mcp.resource.uri` and the span's
      name. The gateway records the query, and a client may put a token in it;
    - the error texts are removed from spans and the resource: `error` and `mcp.error.message`
      with anything below them, except `error.type`, and the span's status message. The gateway writes the request's error there, and the error of a refused
      call names the resource it asked for, query and all. The status code and `error.type` stay;
    - span, event and resource attributes whose key looks like a credential (authorization,
      cookie, password, secret, API key, credential, bearer, or a key ending in `token` in any
      case, such as `accessToken`, also with what was flattened below it) are removed. The
      gateway's token counts (`gen_ai.usage.*_tokens`) stay;
    - any span, event or resource value holding a token in the JWT form is replaced by
      `[redacted]`;
    - the instrumentation scope is replaced by a fixed one.

    If the guard fails, the traces are dropped rather than sent unguarded.
  - It sends traces over OTLP/gRPC to `tempo.traces.svc:4317`. The exporter batches them by their
    encoded size, at most 3 MiB a batch, so one batch fits the trace store's 4 MiB message limit
    and its `local` burst however long a client makes its paths. Inside the cluster this traffic is
    plain gRPC; the network policies limit who may send and receive it.
  - It receives the gateway's access log lines on the same port and runs the same guard on them
    (the processor's log statements). Nested maps and lists in log and resource attributes are
    first flattened into dotted keys (`headers.authorization`, `token.0`), so the rules below
    reach every value. Then `url.query` and the error texts (`error`, `mcp.error.message`) are
    removed with anything below them, query strings are cut from `url.path`, `http.path`,
    `url.full` and `mcp.resource.uri`, credential-like keys are removed (a key ending in `token`
    also with what was flattened below it), token-like values are redacted, and the scope is
    fixed. The exporter batches logs by their encoded size, at most 3 MiB a batch, so one batch
    fits the log store's `local` burst however long a client makes its paths. The two timing fields of model traffic whose names end in `token`
    (`agw.ai.time_per_output_token`, `agw.ai.time_to_first_token`) go too: by name they cannot be
    told from a credential. A body that is not text is emptied; a
    text body loses any query string and token-like value. If the guard fails, the lines are
    dropped. It sends them over OTLP/HTTP to `loki.logs.svc:3100`.
  - It runs as a non-root user with a read-only root filesystem and no capabilities.
- ServiceAccount `otel-collector`, with no role and no token mounted: the collector finds every
  target by a Service's DNS name, the gateway's pods through the gateway module's headless Service
  `agentgateway-proxy-metrics`, so it never reads the Kubernetes API.
- Service `otel-collector` (4317), inside the cluster only.
- NetworkPolicy `otel-collector`: only the gateway's pods reach the collector, and only on 4317.
  The gateway module's NetworkPolicy lets only the collector read the gateway's metrics port. The
  collector reaches only the cluster's DNS, the gateway's pods on 15020, each store on its intake
  and metrics ports (Prometheus 9090, Loki 3100, Tempo 4317, 3101 and 9100), Keycloak on 9000, its
  database instances (not the operator's job pods) on 9187, the rate-limit service on 9090 and the access service on 9090; any
  other connection it opens is refused (decision 0018).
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
- AgentgatewayPolicy `telemetry-access-log` on the gateway's listener `http`: the gateway
  module's access log (the OTel field set with `company`, without `url.query`,
  `mcp.resource.uri`, `error` and `mcp.error.message`), on the console and also exported over gRPC
  to the collector, so neither the console nor the store has those fields; traces keep the
  resource URI without its query. The gateway uses one access-log policy per request, and one on
  a listener comes before the gateway module's on the whole Gateway, so this one replaces it
  (decision 0012). Every listener of the gateway module's Gateway needs one here; a test checks
  that, and that the fields match the gateway module's.
- ReferenceGrant `gateway-telemetry`: lets the gateway's policy name the collector's Service, for
  controllers set to require a grant for references from policies to another namespace.
- ConfigMap `rules-telemetry` in namespace `metrics`: the alerting rules for what this module
  watches (`base/rules.json`), which the metrics store loads and sends to Alertmanager
  ([decision 0013](../../docs/decisions/0013-alerting-rules-in-the-metrics-store.md)). Severity
  `critical` means data is being lost or a part is down; `warning`, that it will be if nothing
  changes:

  | Alert | Fires when |
  |---|---|
  | `GatewayMetricsMissing`, `GatewayDown` (critical) | no gateway is scraped for 10 minutes; a gateway pod does not answer for 5 |
  | `GatewayReplicasMissing` | fewer than the gateway module's 2 replicas have answered their metrics scrape for 10 minutes (none counts as 0); a replica that cannot be scheduled has no address, so it is never listed |
  | `GatewaySendsNoMetrics` | a gateway pod answers its scrape with none of the metrics the collector keeps, for 10 minutes |
  | `GatewayErrors` | more than 5% of requests end with a 5xx status for 10 minutes, with some traffic |
  | `GatewayAvailabilityBudgetBurningFast`, `GatewayLatencyBudgetBurningFast` (critical) | over the last hour and over the last 5 minutes alike, the objective's errors spend at least 2% of its 14-day budget an hour, for 2 minutes |
  | `GatewayAvailabilityBudgetBurning`, `GatewayLatencyBudgetBurning` (critical) | over the last 6 hours and over the last 30 minutes, they spend at least 5% of it in six hours, for 15 minutes |
  | `GatewayAvailabilityBudgetAtRisk`, `GatewayLatencyBudgetAtRisk` | over the last 3 days and over the last 6 hours, they would spend all of it before the 14 days end, for an hour |
  | `GatewayBackendDown` (critical) | every request to a backend failed over the last 5 minutes, at least 5 of them, for 5 minutes |
  | `GatewayBackendErrors` | more than 10% of a backend's requests failed over 30 minutes, at least 20 of them, for 15 minutes (not while `GatewayBackendDown` fires for it) |
  | `GatewayBackendSlow` | more than a quarter of a backend's requests, GET streams and a client's errors (4xx) aside, took longer than the settings' `latency_seconds` over 30 minutes, at least 20 of them, for 15 minutes |
  | `GatewayCompanyLimited` | the gateway's rate limits refused more than 10% of a company's calls over 30 minutes (calls with a refused token aside), at least 20 refused calls, for 15 minutes (the recording rule `gateway:company_limited:ratio_rate30m`; a refused call has `reason="RateLimit"`, mostly with status 200 and 429 for a request without a JSON-RPC id, see the gateway module's README) |
  | `ComponentMissing`, `ComponentDown` (critical) | a health job has no series for 10 minutes; a component does not answer for 5 |
  | `CollectorRefusingData` | a receiver refuses data for 10 minutes (the memory limit) |
  | `CollectorDroppingData` (critical) | an exporter fails to send or queue data for 5 minutes |
  | `CollectorQueueNearlyFull` | an exporter's queue is more than four fifths full for 10 minutes |
  | `MetricsStoreNearSizeLimit` | the store holds more than 90% of its size limit for an hour |
  | `MetricsStoreStorageFailing` (critical) | a compaction, head truncation or the write-ahead log failed in the last hour |
  | `MetricsStoreConfigReloadFailed`, `MetricsStoreRulesFailing` | the configuration or rules did not load; rules fail to evaluate |
  | `MetricsStoreNotificationsFailing`, `AlertManagerNotFound` (critical) | alerts fail to reach Alertmanager; none is found for 10 minutes |
  | `LogStoreDiskNearlyFull` | the disk under the log store's write-ahead log is more than four fifths full (on k3d, the node's disk) |
  | `LogStoreWritesFailing`, `LogStorePanics` (critical) | its disk was full or chunks failed to flush; a part panicked |
  | `LogStoreDiscarding`, `TraceStoreDiscarding` | a store refuses data for 15 minutes |
  | `LogStoreRetentionStalled` | no retention pass for 3 hours on a store that has answered for 3 hours |
  | `TraceStoreFlushFailing` (critical) | a block's flush to storage failed again on its retry, or a block failed to complete, in the last 30 minutes |
  | `TraceStoreFlushRetrying` | a flush to storage failed in the last 30 minutes (it is retried until it succeeds) |
  | `TraceStoreBlocksNotCompleted` | write-ahead blocks wait for completion and none completed for 45 minutes |
  | `TraceStoreBlocksNotCleared` | blocks were flushed one to two hours ago and none was cleared from the live store in two hours, for 15 minutes |
  | `TraceStoreRetentionStalled` | no retention run (hourly) for 3 hours while the store holds blocks, live or marked for deletion, and has answered that long |
  | `TraceStoreStorageErrors` | retention or compaction failed in the last hour |
  | `TraceStoreVolumeNearlyFull` | the filesystem under the trace store's volume is more than four fifths full for 10 minutes (on k3d, the node's disk) |
  | `IdentityMetricsMissing` | no Keycloak replica or no database instance is scraped for 10 minutes |
  | `IdentityReplicaDown`, `IdentityUnavailable` (critical) | a Keycloak replica does not answer for 5 minutes; the collector finds no ready, answering replica for 2 (if none is ready, nobody can sign in; if they are, the collector does not reach them; silent while the collector itself is missing, which `ComponentMissing` reports) |
  | `IdentityReplicasMissing` | fewer than the module's 2 Keycloak replicas or database instances are ready and answering for 10 minutes (none counts as 0) |
  | `IdentityServerErrors` | more than 5% of Keycloak's requests (its health and metrics paths aside) end with a 5xx status for 10 minutes, and at least 5 did in the last 10 minutes |
  | `IdentityDatabaseConnectionsExhausted` | requests on a Keycloak replica wait for a database connection for 5 minutes |
  | `IdentityDatabaseInstanceDown` | a database instance does not answer, or reports PostgreSQL down, for 5 minutes |
  | `IdentityDatabaseNoPrimary` (critical) | no ready instance the collector reaches reports being the primary for 2 minutes (nothing accepts writes, or the collector does not reach them; silent while the collector itself is missing) |
  | `IdentityDatabaseReplicaNotStreaming` | a replica does not stream from the primary for 5 minutes (no WAL receiver, or one waiting or restarting) |
  | `IdentityDatabaseReplicaLagging` | a replica has replayed nothing newer than 2 minutes ago, for 10 minutes |
  | `IdentityDatabaseVolumeNearlyFull` | the filesystem under an identity database claim has less than 20% available for 15 minutes |
  | `IdentityDatabaseVolumeMetricsMissing` | the database scrape exists but fewer than two claims have usable available and capacity measurements for 15 minutes |
  | `IdentityBackupOverdue` | the newest verified backup of the identity database is more than 26 hours old or more than 5 minutes in the future (a clock went back), or no database instance reports one, for an hour. It also fires when none ever completed, and does not go silent when the measurement stops ([identity](../identity/README.md#backups)) |
  | `IdentityBackupCopyOverdue` | once copies outside the cluster are set up: the data in the newest one is more than 28 hours old or more than 5 minutes in the future, for an hour. Before the first copy, the time counts from the setup ([identity](../identity/README.md#copies-outside-the-cluster)) |
  | `RateLimitDown` | the collector finds no ready, answering rate-limit service for 5 minutes (none counts as 0): its store does not answer, the service is down, or the collector does not reach it. If the service is not ready, the gateway limits each replica on its own buckets only. Silent while the collector itself is missing |
  | `RateLimitUnreachable` | the gateway ended at least 10 calls within 10 seconds in 10 minutes that matched a route and passed its token check and its own buckets (any `reason` but `JwtAuth`, `DirectResponse`, `Overload` and `RateLimit`, which the gateway gives before or at its limits, and a route other than `unknown`), and a ready rate-limit service counted none of them in 11 minutes (`ShouldRateLimit` answers; none listed counts as 0, and a count that first appears in that time counts whole, even when its replica is gone again), for 5 minutes: the gateway cannot reach a service that runs, so each replica limits on its own buckets. While calls go on it fires about 15 minutes after the gateway stops reaching the service. The gateway counts a call when it ends, so calls that take more than 10 seconds, long-lived event streams among them, are left out, and a single gateway replica that cannot reach the service while another can is not seen: the service's count does not say which replica asked. Silent while the service is not ready (`RateLimitDown`) or the collector is missing |

  A block older than the retention is not measured directly: the store reports no block's age.
  Each hourly retention run marks every block past the retention and deletes the ones marked an
  hour before, so a block that outlives the retention by more than about 3 hours means runs did
  not happen (`TraceStoreRetentionStalled`) or failed (`TraceStoreStorageErrors`). "Answered for 3 hours" counts successful scrapes (at least
  340 of the last 360), so a store that restarted or was down is not reported as stalled.

  The gateway's objectives come from the settings' `[slo]` table
  ([decision 0015](../../docs/decisions/0015-gateway-objectives-and-burn-rate-alerts.md)):
  **availability**, the share of requests not answered with a 5xx status, and **latency**, the
  share of requests other than GET (mostly event streams kept open) answered within
  `latency_seconds`. Calls the gateway's rate limits refused (`reason="RateLimit"`) are left out of
  both (decision 0016). Recording rules hold each objective's error ratio over 5 minutes, 30 minutes,
  1 hour, 6 hours, 3 days and 14 days (`gateway:slo_availability_errors:ratio_rate1h`,
  `gateway:slo_latency_errors:ratio_rate14d`, ...) and the targets
  (`gateway:slo_availability:objective`, `gateway:slo_latency:objective`); the burn-rate alerts
  and the health dashboard read them. A burn alert needs at least 10 requests in its long window.

  A backend is an MCP server, or a service, the gateway sends requests to; its alerts and the
  recording rules `gateway:backend_requests:rate5m`, `gateway:backend_errors:ratio_rate5m` (and
  their 30-minute twins) and `gateway:backend_slow:ratio_rate30m` are per `backend` label. A
  backend's failures are the 5xx answers whose `reason` points at it. On the pinned gateway,
  measured against test servers:

  | A backend that | Status | `reason` |
  |---|---|---|
  | answers | its own (2xx, 4xx) | `Upstream` |
  | is an MCP server answering 500 | 500 | `MCP` |
  | is an MCP server refusing connections | 500 | `MCP` |
  | is slower than the route's timeout | 504 | `Timeout` |
  | is a plain HTTP service refusing connections | 503 | `UpstreamFailure` |

  From the gateway's source, not measured: a backend with no healthy endpoint, or whose name does
  not resolve, is answered 503, and one that does not exist or is not valid, 500; all with reason
  `NoHealthyBackend`.

  Other 5xx reasons (`Internal` and the like) are the gateway's own, and requests it refused before
  choosing a backend carry `backend="unknown"`; neither counts against a backend. The MCP request
  counter marks an MCP backend's failure as `agentgateway_mcp_requests_total{outcome="gateway_error"}`,
  per route and MCP method, but it has no backend label, so these rules read the request counter
  and the duration histogram. One caveat: an MCP method a stdio backend cannot serve is answered 503 with
  reason `MCP` too, so a client that keeps asking for one makes such a backend look failing.

When a new gateway version adds a label, the guard drops it until the label is added to the list
in `collector.json` and to `GATEWAY_LABELS` in `tests/telemetry_test.py`. Never add a label that
names a user.

## Identity database space

In the local profile, [identity-volume](profiles/local/identity-volume.yaml) runs a separate
collector on each eligible Linux node. It reads the local kubelet's HTTPS `/metrics` on port
10250 every 30 seconds. The node IP comes from the pod's status. The serving certificate
must cover that IP and chain to the cluster CA. Redirects are off. The reader sends only
`kubelet_volume_stats_available_bytes` and `kubelet_volume_stats_capacity_bytes` for numbered
`keycloak-db-` data claims in namespace `keycloak` to Prometheus over OTLP. Its job is
`identity-volume`. Prometheus also creates target metadata.

Only this reader has `get` on `nodes/metrics`. **This permission covers every node's metrics**,
including other workloads. The reader filters what it sends, not what the kubelet lets it
read. It cannot list nodes, read Secrets or use the node proxy. Its projected token rotates.
The main collector still has no token. No port accepts incoming scrapes. The base policy
allows DNS and the metrics store. On k3d it can also block the reader's own node.
See [decision 0024](../../docs/decisions/0024-identity-volume-measurement.md).

**Local node access.** For k3d, review the InternalIP of each Linux node with the
operator's `kubectl get nodes -o wide`. After the telemetry namespace exists, render an
additional NetworkPolicy with each approved address as a separate argument. For example,
with the two node addresses in local shell variables, run the following from the repository root.

```sh
python modules/telemetry/admin/volume_nodes.py "$SERVER_IP" "$AGENT_IP"
```

Review the JSON and apply it to the intended local cluster. Keep the output outside git.
The command accepts individual RFC 1918 IPv4 addresses only. The policy lets every reader
reach TCP 10250 on those nodes, one /32 per node. The reader still uses its own node IP
and verifies the serving certificate. The command neither reads the cluster nor grants
node discovery to the reader. Replace the policy with the full current list when nodes
change. Remove `identity-volume-nodes` from `telemetry` when retiring the reader.
If a claim lacks either gauge, check this policy and the reader logs before relying on alerts.

The alert pairs available and capacity bytes from the same claim and node before taking the
lowest available fraction per claim. A missing pair or zero capacity cannot indicate a full
disk. Check the separate missing-measurement warning, kubelet TLS and the volume plugin.
On k3d the measurement covers the backing filesystem, often shared with other workloads.
The dashboard still estimates database and WAL use against the requested 1 GiB. See
[identity storage](../identity/README.md#local-database-storage) for existing volumes.

## Values

- `PLATFORM_SLO_AVAILABILITY`, `PLATFORM_SLO_LATENCY_SECONDS`, `PLATFORM_SLO_LATENCY`: the
  gateway's objectives, from the settings' `[slo]` table, which the rules read.

## Secrets

No operator-supplied secrets. The local volume reader projects its service account token.

## Profiles

- `local`: every call is traced, including one whose caller sent a trace context marked not
  sampled, so one test call shows up in the store.
- `cloud`: not yet; it comes with the cloud layer.

## Check isolated MCP audit batches

Use `modules.telemetry.admin.mcp_audit` for a dedicated export of MCP tool calls from
a trusted standalone gateway. Verify the caller's JWT at the gateway and protect the path
to the collector. Only accept company and subject claims assigned by the trusted issuer.
The decoder checks the expected issuer and company list. It cannot authenticate log input.
Never use a client-supplied export to authorize access.

```python
from modules.telemetry.admin import mcp_audit

issuer = "https://identity.example.invalid/realms/test"
batches = mcp_audit.prepare(export_bytes, issuer=issuer, companies={"north", "south"})
```

Supply one uncompressed OTLP/HTTP JSON logs request as UTF-8 bytes, at most 4 MiB and
2,048 calls. The standalone `access_log(port)` policy sends only tool calls to a loopback
OTLP/gRPC collector. It sends the verified actor to this separate destination and omits the
actor from console requests. Configure the collector to export JSON as in
[the isolated check](tests/audit.py). Use a dedicated pipeline with restricted access.
The ordinary cluster logging policies and storage are unchanged.

Attribution stops at the company and subject. Group membership alone cannot establish
the department or team the caller acted for. The decoder checks attribute values on
resources, instrumentation scopes and records, including fields omitted from the output.
Use finite numbers, decimal strings for integers and at most 16 nested collections.

Each company present gets a batch with the issuer and its calls in input order. Company
and target names are lowercase DNS labels, the subject is a lowercase UUID and tool names
use up to 128 ASCII letters, digits, underscores, dots or hyphens. The batch keeps the event
time in Unix nanoseconds, subject, target, tool, HTTP status and outcome. HTTP 4xx and 5xx
take precedence as `gateway_error`, then an MCP error code gives `protocol_error`.
A result can report `success` or `tool_error` on 2xx. Without a result the gateway reports
`unknown`. Missing required evidence, dropped attributes, duplicate keys, an unexpected
company or a malformed call raise `mcp_audit.Invalid` for the whole export. Set it aside
privately. Keep payloads, session identifiers and error text out of audit storage.

Store `batch.data` under that company's access controls and retain `batch.receipt`
independently. To check a retrieved batch against the original receipt use
`mcp_audit.verify(data, company=company, issuer=issuer, receipt=receipt)`. The SHA-256
digest covers the exact bytes, company and issuer. Anyone who can replace both data and
receipt can recompute it. It provides no signature, stream completeness, independent
storage or retention enforcement. Logging happens after dispatch. Calls requiring a
durable audit record before dispatch still need admission controls.

For a local check, use a disposable Python environment with the optional gateway verification
packages and pre-cache these Linux amd64 images in Docker.

```sh
python -m pip install 'PyJWT[crypto]==2.15.1' 'cryptography==51.0.1'
docker pull --platform linux/amd64 cr.agentgateway.dev/agentgateway:v1.8.1@sha256:d6298255637ec9712b02287d7eb097dc419dd2093b0946567714b51838b9b695
docker pull --platform linux/amd64 otel/opentelemetry-collector-k8s:0.166.0@sha256:63bcccd12e33bc33eccd8b2d207463c983fd1b452c7c6f02d6cb9758c5d553b7
docker pull --platform linux/amd64 docker.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
python -m modules.telemetry.tests.audit
```

The check generates two synthetic identities, shares one isolated network namespace between
the gateway, collector and probe, and mounts the workstation probe source read-only. It
publishes no ports. It checks console redaction, export fields, a successful lookup, a tool
error, a protocol error and receipts. Only the disposable gateway uses local Docker logs.
The check removes its containers on exit. It makes no cluster changes.

## Tests

`tests/telemetry_test.py` checks the following:
- every metrics pipeline runs the memory limiter, then the guard, then batching;
- the guard is exactly the statements above: it keeps `company` and the gateway's labels, drops
  every user label, keeps only the target's resource attributes, and fails closed;
- the scrape limits, no redirects, and the metric-name filter;
- every traces pipeline runs the memory limiter, then the trace guard, and its exporter batches by
  bytes in batches that fit the trace store's message limit and `local` burst; the guard is
  exactly its statements, reaches flattened keys, removes every credential-like key in the test's
  list, the error texts and the status message, keeps the gateway's own keys and `error.type`,
  redacts token-like values and cuts query strings;
- traces come in only over OTLP/gRPC and go only to the trace store;
- every logs pipeline runs the memory limiter, then the same guard's log statements, and its
  exporter batches by bytes in batches that fit the log store's `local` burst; logs come in only over OTLP/gRPC and go only to the log store;
- the access log uses the OTel field set, drops `url.query`, `mcp.resource.uri`, `error` and
  `mcp.error.message` for the console and the export alike; rendered alone, the gateway module
  has one access log on the whole Gateway, and this module one per listener of that Gateway with
  the same fields and the export; no other module sets one;
- the gateway adds only `company`, sends traces to the collector over gRPC, samples a tenth of new
  calls (every call on `local`), and follows the caller's choice;
- the collector scrapes only the gateway's metrics port, and sends only to the metrics store;
- the health receiver feeds only its own pipeline, with its own guard; each job's allow-list keeps
  the families the acceptance check lists, and its guard the label keys it lists; each store's job finds the
  rendered Service of that module by name and port, and the module's network policy lets the
  collector reach that port; the collector serves its own metrics on loopback only;
- the collector has no role and mounts no token; the gateway's job finds the proxy pods through
  the gateway module's headless Service, which the gateway's policy admits the collector to;
- the network policies of the collector, the gateway and the three stores, and the reference grant;
- the rendered ConfigMap is the file the tests read.

`tests/alerts_test.py` checks that every alerting rule names only series the metrics store
receives (a health job's listed families, `up`, the gateway's metrics) and only jobs that exist,
has a severity, a summary and a description, and fires in a unit test. `make rules` runs those unit
tests, `tests/rules-test.yml`, with the metrics store's pinned promtool: each alert fires on series
in its state, and the ones that could be noisy stay silent where they should (a client's errors, a
store that just started or mostly did not answer, a retention pass every hour, blocks that wait
while others complete, a failed flush that a retry wrote, a healthy gateway). The gateway's metrics are named exactly
(`GATEWAY_METRICS` in that test), so a misspelt name fails even when the unit test repeats it.
Recording rules are held to the same names, and to a `level:metric:operation` name of their own
that no received series has. The rules read the `[slo]` values, so the tests and `make rules`
read them with the committed example settings' values in place (0.995, 2.5 seconds, 0.95), and the
objectives' unit tests assume those. `tests/gateway_slo_test.py` checks that no rule or dashboard
reads further back than the 14-day window, which leaves a day of the metrics store's retention;
that each recording rule reads the window its name says; that each burn's rate spends the share
of the budget its description names; that the fastest burn can fire at the loosest target the
settings allow; and that the latency rules name the settings' bucket the way the store writes it.
`tests/gateway_backends_test.py` checks that the rules and the gateway dashboard count the same
requests as a backend's failures, that requests without a backend are left out, and that each
backend alert is per backend and names it.
A dashboard reads the 14-day ratios, which run every 15 minutes, through `last_over_time` over 20
minutes, since the store looks back only 5 minutes for a series' latest value; the test holds that
too. `tests/rules_check_test.py` runs `make rules`' script with a stand-in for Docker: promtool gets
a substituted copy, and when no temporary folder can be made the script stops before writing.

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
  span's `http.path`, was in none of the stored traces, nor was an API key in a query string;
- a gateway with this access-log setting wrote console lines with `company` and no query string,
  and its lines reached the pinned log store with `company` (`acme`, or `unknown`). A gateway that
  kept `url.query` still left no query in the store: the collector's guard removed it;
- the collector with this configuration, in containers with the pinned stores under their
  Services' names, stored the collector's and the stores' health jobs as `up 1` with only allowed
  names and checked labels; a paused store showed as down, and a store that was not there produced no series and
  no error. A guard without the summary condition dropped the metrics and log stores' scrapes
  whole. Logs pushed to the log store with a marked `User-Agent`, one of them refused as too old,
  left no trace of the marker in the metrics store, and the refusal arrived as
  `loki_discarded_samples_total` with its reason;
- records sent straight to the pinned collector with a nested `authorization` key, a nested
  credential in a resource attribute, a token in a list, a list under `token` and under
  `url.query`, a query in `url.path` and in the text, an error quoting a URI with a key, a body
  that was not text and `mcp.error.message` reached the store with none of those values;
- the pinned metrics store loaded these rules and evaluated each without error, and reloaded a
  changed rule file without a restart. The collector, scraping a target whose metrics its keep
  filter dropped, sent `scrape_samples_post_metric_relabeling 0` with `up 1`, which
  `GatewaySendsNoMetrics` reads;
- the pinned trace store, with its flush target made read-only, failed a block's flush and its
  retry; `TraceStoreFlushFailing` and `TraceStoreFlushRetrying` fired on its own counters and
  reached Alertmanager. Once the folder was writable, the retry wrote the block, and the live
  store cleared it 20 minutes later as `blocks_cleared_total{block_type="complete"}`, the series
  `TraceStoreBlocksNotCleared` reads, and reported `tempodb_blocklist_length`, which it keeps
  (at 0 when only blocks marked for deletion are left) while it holds any block;
- the volume sidecar on a volume filled to 90% reported it, and `TraceStoreVolumeNearlyFull`
  fired (the test volume was tmpfs, which the sidecar skips by default, so that run alone did not
  skip it).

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

For the components' health, a few minutes after the collector starts (series from an earlier
configuration count until they are 5 minutes old):

```bash
kubectl -n metrics port-forward statefulset/prometheus 9090:9090 &
python modules/telemetry/tests/health_acceptance.py --prometheus http://127.0.0.1:9090
```

The check requires both measured byte series on the same node for each of two distinct
database claims. It rejects unexpected volume labels, invalid values and zero capacity.
For the main collector it fails unless each health job has a current `up` of 1 on every replica it should have (two
each for `identity` and `identity-database`, one for the others), each replica sends its own
required health series now (the collector's accepted, refused and sent points, queue size and
uptime; each store's readiness and storage; Keycloak's requests and pool; each database instance's
state, role, streaming, sizes and WAL, with PostgreSQL up; the rate-limit service's answer and store
command times, present once the gateway has asked it for a count), a job sends only the families the check
itself lists, and carries only the label keys it lists for that job. The lists are the check's own,
not read from `collector.json`, so a widened allow-list there fails it, and the unit tests hold the
two equal. `tests/telemetry_health_acceptance_test.py` runs it against a fake store.

Keycloak's `uri` label must be a fallback (`NOT_FOUND`, `REDIRECTION`, `UNKNOWN`, `root`), a
management route (`/metrics`, `/health/...`), or a route whose parts are templates (`{realm}`,
`{path:.*}`) or the static words of the pinned Keycloak's routes, with `{realm}` where a realm
goes. The words are in `tests/keycloak-route-words.txt`, written from the `@Path` values in the
image's own jars; the check prints how many routes failed, never their values. When the identity
module's Keycloak image changes, a unit test fails until the words are written again from the new
image (its jars are read as data, never run):

```bash
docker create --name kc-words quay.io/keycloak/keycloak:<version>@sha256:<digest>
mkdir -p kc-jars && for f in $(docker run --rm --entrypoint ls quay.io/keycloak/keycloak:<version>@sha256:<digest> /opt/keycloak/lib/lib/main | grep '^org.keycloak\.'); do
  docker cp "kc-words:/opt/keycloak/lib/lib/main/$f" kc-jars/; done
docker rm kc-words
python -I modules/telemetry/tests/route_words.py kc-jars quay.io/keycloak/keycloak:<version> \
  > modules/telemetry/tests/keycloak-route-words.txt
```

For traces, within 15 minutes of some calls:

```bash
kubectl -n traces port-forward statefulset/tempo 3200:3200 &
python modules/telemetry/tests/traces_acceptance.py --tempo http://127.0.0.1:3200
```

It reads the newest 20 gateway traces and fails unless there is at least one, each call's span has
`company`, no span keeps `url.query`, an error text or a status message, a query string in its
name, `url.path`, `http.path`, `url.full` or `mcp.resource.uri`, a credential-like key or a
token-like value, the resource has none of those either, and the scope is the guard's. It reads
the guard's credential and token patterns from `collector.json`, and it names a span by its trace
id and its place in the trace, never by its name, keys or values. `tests/telemetry_traces_acceptance_test.py` runs it against a fake
store; against the pinned store it passed on guarded traces and failed on one sent around the
guard.

For logs, within 15 minutes of some calls:

```bash
kubectl -n logs port-forward statefulset/loki 3100:3100 &
python modules/telemetry/tests/logs_acceptance.py --loki http://127.0.0.1:3100
```

It reads every gateway log line in the window, a page at a time (it fails past 20,000 lines; use
a smaller `--minutes`), and fails unless there is at least one, each has `company` and the guard's
scope, and none keeps `url_query`, a query string in a path, a URI or its text, a credential-like
key or a token-like value. It reads the guard's patterns from `collector.json`. A failing line is
named by its timestamp only, and no key or value from the store is printed, so the check never
prints the secret it found.
`tests/telemetry_logs_acceptance_test.py` runs it against a fake store; against the pinned store it
passed on guarded lines and failed on one sent around the guard.
