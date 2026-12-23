# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- [Measure local MCP launches on Windows](docs/diagnose-mcp.md) with
  `python -m platformctl diagnose-mcp --duplicates`. Compare owners, private RAM
  and committed memory. Supply verified source labels to estimate the effect of
  keeping one copy per matching set. Run [memory history](docs/diagnose-mcp.md#compare-memory-over-time)
  in the foreground to compare MCP and system memory over time.
- Each access replica reports the space of its audit volume and whether it can save records, on a
  metrics port only the telemetry collector reaches. Alerts fire when a volume is nearly full, when
  records cannot be saved and when a replica is missing. The `access` module now needs the `metrics`
  module ([audit records](modules/access/README.md#audit-records)).
- Encrypted copies of the identity backups outside the cluster, once you create the Secret
  `keycloak-backup-copy`. Only your private key, which never enters the cluster, opens one, and
  `IdentityBackupCopyOverdue` fires when none is recent
  ([copies](modules/identity/README.md#copies-outside-the-cluster)).
- Encrypted copies of the audit records outside the cluster every 15 minutes, once you create the Secret
  `access-audit-copy`. `audit_copy.py open` decrypts them and checks them as one trail, and
  alerts fire when a replica's copies fall behind or never began
  ([copies](modules/access/README.md#copies-outside-the-cluster)).
- An `access` module, which decides each request to a protected MCP server from the realm's current
  groups and your rules, for every user, and refuses when it has no current answer. Protect a server
  with `python -m modules.access.admin.policy` ([access](modules/access/README.md)).
- The `access` module saves an audit record of each tool call before the call goes on, and refuses the
  call when it cannot. `trail.py` checks the records and exports one company's
  ([audit records](modules/access/README.md#audit-records)).
- The identity database is backed up every day to its own volume. Each dump is restored and compared
  with the source before it counts, seven are kept, and the alert `IdentityBackupOverdue` fires when
  no verified backup is recent ([backups](modules/identity/README.md#backups)).
- Prepare [per-company MCP audit batches](modules/telemetry/README.md#check-isolated-mcp-audit-batches)
  from a trusted OTLP export. Run `python -m modules.telemetry.tests.audit` to check the
  gateway, collector, redaction and receipts in isolation. Receipts cover the calls received
  and cannot establish whether any calls were lost.
- Run `python -m modules.identity.tests.restore` for an
  [isolated identity restore drill](modules/identity/README.md#check-a-restore-in-isolation).
  The check restores a PostgreSQL dump of a synthetic realm and verifies its discovery
  issuer and public RSA signing keys.
- Local settings in `config/platform.local.toml`, which git ignores. `python -m platformctl values`
  (or `make values`) validates them against the modules present and renders the `platform-values`
  ConfigMap that Flux substitutes into the manifests.
- The module contract: each module has a `module.toml`, a README and a `local` profile, and a
  `cloud` profile once it can be tested on a managed cluster. `python -m platformctl lint` checks
  it, and `make render` builds every profile and refuses any substitution that is not a declared
  platform value.
- `make check`, which runs the lint, the unit tests, the renders and the shell syntax checks, and
  `make scrub`, which keeps the words on a private list out of everything a push publishes.
- The architecture and decision records for a platform serving many companies (company,
  departments, teams, users) and thousands of users.
- The first modules, on the `local` profile: `identity` (the OpenID Connect server every token
  comes from), `gateway-controller`, `gateway` (one MCP endpoint that refuses any call without a
  valid token) and `mcp-test` (a test MCP server behind it).
- The gateway's acceptance check, `modules/gateway/tests/acceptance.py`, which tests a running
  platform from outside: what the gateway must let through and what it must refuse.
- [Workstation gateway check](modules/gateway/README.md#check-a-workstation-gateway-in-isolation)
  runs two synthetic MCP clients against one read-only inventory server through a loopback
  gateway. It requires Python 3.11 or later, a local Docker engine for Linux amd64 and two
  cached, pinned images. It leaves installed clients unchanged.
- [Workstation HTTP profiles](modules/gateway/README.md#preview-a-workstation-http-profile)
  let you preview a shared MCP route with `python -m platformctl workstation FILE`.
  The command prints loopback addresses from a TOML file without installing a gateway.
  The isolated gateway check can use the same file with its synthetic inventory server.
- [Client transport conversion](modules/gateway/README.md#switch-a-standalone-client-registration)
  prepares an HTTP registration from one standalone JSON or TOML stdio file. Keep the
  workstation profile, both files and the conversion receipt unchanged to restore the
  original bytes. Both commands write new files in a directory that supports hard links.
- `python -m platformctl flux` (or `make flux`), which writes the Flux objects that install the
  enabled modules from a pinned tag or commit, each after the modules it needs. The settings gain
  a required `[source]` table with the repository URL and that tag or commit.
- A `postgres-operator` module, which runs the platform's PostgreSQL databases.
- `modules/identity/tests/acceptance.py`, which checks a running identity module (database
  instances, ready replicas, one shared cache), and `signing_key.py`, the check for each step of a
  signing-key rotation.
- `modules/identity/admin/companies.py`, which links each company's OpenID Connect provider to
  exactly one company. Every sign-in through that provider sets the user's `company` from the
  link, and access tokens carry it as the `company` claim. Links are created disabled; `enable`
  switches one on only when it is complete. The module README's "Adding a company" explains the
  steps.
- Keycloak reads the client secrets of company providers from the Secret `keycloak-vault`
  (optional), never from its database.
- Modules may hold an `admin/` folder for tools an administrator runs.
- A `cert-manager` module, which issues and renews the platform's TLS certificates, and a
  `certificates` module with the issuer every module asks for, `platform`. On the `local` profile
  it is a CA made in the cluster, which signs only names under the platform's domain. Its README
  explains how to trust it on a workstation and what that trust means.
- `modules/certificates/tests/acceptance.py`, which checks that every platform host is served
  with a certificate from that CA.
- On the identity module's `local` profile, a stand-in company, the realm `demo-company`, for
  trying company sign-in without an outside service. Each fresh sign-in there asks for a password
  and a one-time password, and no client of the realm accepts a password alone. The module README
  shows how to link it and sign in through it.
- `companies.py link --same-keycloak`, for a company whose provider is a realm of the same
  Keycloak. Keycloak then calls that realm on its own Service, so it needs no extra DNS entry and
  no extra trusted CA.
- `modules/identity/tests/broker.py`, which checks from outside, without signing anyone in, that a
  company sign-in goes through the broker to the company's provider with a correct authorization
  request, and that the company answers it.
- Metrics: the `metrics` module (a Prometheus store that takes metrics over OTLP and keeps 15 days
  or 8 GB) and the `telemetry` module (an OpenTelemetry Collector that carries the gateway's
  metrics there). The gateway labels its request metrics with the caller's company; the collector
  drops every label, exemplar or attribute that could name a user, and
  `modules/telemetry/tests/acceptance.py` checks the result on a cluster.
- Traces: the `traces` module (a Tempo store that takes traces over OTLP and keeps them for 72
  hours) and a traces pipeline in the `telemetry` module. The gateway traces a tenth of new calls
  (every call on the `local` profile) and every call its caller already traces, and each call's
  span carries the caller's company. The collector removes query strings, credential-like
  attributes and token-like values before anything is stored, and
  `modules/telemetry/tests/traces_acceptance.py` checks the stored traces on a cluster.
- Logs: the `logs` module (a Loki store that takes the gateway's access logs over OTLP and keeps
  them for seven days; on the `local` profile it limits what it takes in, so the logs fit its
  volume) and a logs pipeline in the `telemetry` module. Each access log line carries the caller's
  company; the collector removes query strings, error texts, credential-like attributes and
  token-like values before anything is stored. `modules/telemetry/tests/logs_acceptance.py` checks
  the stored lines on a cluster, and `modules/logs/tests/store_acceptance.py` the store itself.
- `modules/traces/tests/store_acceptance.py`, which checks a running trace store: the retention
  and the times its `local` limit is computed from are in effect and not overridden, usage
  reporting is off, everything it writes is under its volume, the `local` limits are in effect,
  and it has one tenant.
- Health metrics: the `telemetry` module's collector sends its own metrics (received, refused,
  sent and failed items, queue sizes, uptime, memory) and the metrics, log and trace stores'
  metrics to the metrics store, each component under its own job (`collector`, `metrics-store`,
  `log-store`, `trace-store`). Each job keeps only listed health metrics and label keys, nothing
  about requests. The trace store serves its metrics on an internal listener (3101) without its
  query API, and only the collector may reach it. `modules/telemetry/tests/health_acceptance.py`
  checks on a cluster that every component is up and sending its health.
- Alerting: modules ship alerting rules as a ConfigMap `rules-<module>` that the metrics store
  loads (decision 0013). An `alerts` module runs Alertmanager, which sends alerts to the webhook
  address in the Secret `alertmanager-receiver` that you create, and an always-firing Watchdog to a
  second address in it that a service outside the platform watches, so a stopped metrics store or
  Alertmanager is noticed too. `modules/alerts/tests/acceptance.py` checks on a cluster that a test
  alert reaches your receiver.
- The `telemetry` module's alerting rules watch the gateway (missing, down, answering without
  metrics, server errors), the collector (refused or dropped data, full queues), and the metrics,
  log and trace stores (down, disk or volume nearly full, failing writes or flushes, refused data,
  blocks not completed or cleared, retention stalled). Its README lists each alert.
- The trace store's pod reports the free space of its volume, which the store itself does not:
  a read-only sidecar on port 9100, read by the collector as the health job `trace-store-volume`.
- `make rules`, part of `make check`, runs every module's rule tests with the metrics store's pinned
  promtool. `make check` now needs Docker.
- Dashboards: the `dashboards` module runs Grafana for the platform's operators at
  `grafana.<domain>`. Users sign in only through the identity module's `mcp` realm, with the client
  roles `viewer` and `editor`; a company's user is refused, and no one signs in with a password.
  The metrics, log and trace stores are its data sources, and it ships two dashboards: the
  gateway's use per company, and the platform's health. `modules/dashboards/admin/client.py`
  creates or repairs its Keycloak client, and `modules/dashboards/tests/acceptance.py` checks a
  running module. Other modules add dashboards as a ConfigMap `dashboards-<module>` (decision
  0014).
- The `logs` module's query port (3102), which passes Loki's read API only, GET only. Readers use
  it, so nothing they send can flush, stop or write to the store.
- Identity health: the `telemetry` collector scrapes each ready Keycloak replica and each ready
  PostgreSQL instance of the `identity` module as the health jobs `identity` and
  `identity-database`, through headless Services the module adds (`keycloak-metrics`,
  `keycloak-db-metrics`) that list ready pods only. A monitoring query of the module's own reports
  whether each database replica streams from the primary. Eleven alerting rules watch a replica
  down or missing, no Keycloak replica ready, server errors, requests waiting for a database
  connection, an instance down, no primary, a replica not streaming or lagging, and a database
  volume nearly full (an estimate); the health dashboard has a panel behind each. The health
  acceptance check covers both jobs, and Keycloak's request routes must be templates of the pinned
  Keycloak's own routes, listed in `modules/telemetry/tests/keycloak-route-words.txt`.
- `modules/identity/admin/replica.py`, which checks the identity database's replica and rebuilds
  one that fell too far behind to stream again: it fences the replica, waits until its PostgreSQL
  has stopped, deletes its volume claim and pod only if it is neither the current nor the target
  primary, and lifts only the fence it set.
- Service-level objectives for the gateway, over 14 days and all companies' requests:
  availability (requests not answered with a server error) and latency (requests other than GET
  answered within a threshold). Each has three burn-rate alerts: critical when 2% of the error
  budget goes in an hour or 5% in six hours, a warning when the budget would not last the window.
  The health dashboard shows both objectives and the budget left. Decision record 0015.
- Health per gateway backend (each MCP server or service the gateway sends requests to): its
  request rate, the share of its requests that failed (a server error it answered, a refused
  connection, a timeout, no healthy endpoint), and the share that was slow. Alerts name the
  backend: `GatewayBackendDown` (critical) when it fails every request, `GatewayBackendErrors`
  when more than 10% fail, and `GatewayBackendSlow`. The gateway dashboard shows calls, failures
  and duration per backend.
- Limits at the gateway: each user, and each company with all its users, may send so many requests
  a second with a burst on top, and no MCP message may be larger than a set size. A call over a
  limit is refused with a JSON-RPC error (or a tool error for `tools/call`) that says when to
  retry; a larger request is refused with 413. Each gateway replica counts on its own. The
  `GatewayCompanyLimited` warning names a company whose calls are often refused, and the gateway
  dashboard shows refused calls per company. The gateway's acceptance check tests both limits.
  Decision record 0016.
- A `ratelimit` module: a rate-limit service and an in-memory store that count each user's and
  each company's calls once for all gateway replicas, in one-minute windows of a minute's requests
  plus one burst, from the same `[limits]` settings. The `RateLimitDown` warning says when no ready
  service answers, and the health dashboard shows it. Its acceptance check,
  `modules/ratelimit/tests/acceptance.py`, checks its health and the limits it loaded. Decision
  record 0017.
- Limits on what the internal services reach: Prometheus reaches only the cluster's DNS and the
  alerts module's Alertmanager; Grafana only DNS, Keycloak and the three stores' query ports; the
  rate-limit service only DNS and its store; Loki, Tempo and the rate-limit store reach nothing.
  Any other connection they open is refused. Decision record 0018.
- The gateway module's headless Service `agentgateway-proxy-metrics`, which lists every proxy
  replica (ready or not) on its metrics port, so the telemetry collector finds them by name.
- Limits on what Keycloak, Alertmanager and the MCP test server reach: the cluster's DNS, their
  destinations inside the cluster, and TCP 443 on addresses outside the private, shared, loopback
  and link-local ranges (for the companies' identity providers, the alert receivers and the npm
  registry). Any other connection they open is refused. Decision record 0019.
- The `GatewayReplicasMissing` warning: fewer than the gateway module's two replicas have answered
  their metrics scrape for 10 minutes (a replica that cannot be scheduled, was evicted or does not
  answer).
- The `RateLimitUnreachable` warning: the gateway serves calls that a ready rate-limit service
  never counts (a removed ReferenceGrant, a changed network policy), so each gateway replica limits
  on its own buckets only. `RateLimitDown` still covers a service that is not ready.
- [Application registrations](docs/registry.md) in TOML declare ownership, budgets and approved
  model aliases. See `config/registry.example.toml`. The `list` and `resolve` subcommands of
  `python -m platformctl registry` list applications and resolve an approved model alias for
  one company, application and environment.
- The [local chat adapter](modules/gateway/README.md#stream-text-and-cancel-a-local-request)
  routes ordinary or streaming text to a loopback provider. It supports cancellation, request
  tracing and optional shared per-application reservations against the registered budgets.
  It requires a caller verifier and runs separately from the installed gateway.
- The [local chat adapter](modules/gateway/README.md#compare-a-local-models-input-estimate-with-its-usage-report)
  can count a formatted prompt with llama.cpp before reserving quota. Its local event
  shows the reservation and any valid usage report separately for ordinary and streamed replies.
- The [local model quota client](modules/gateway/README.md#connect-the-model-budget-to-valkey-over-mutual-tls)
  can reserve a shared budget directly in Valkey over mutual TLS. If a reply is lost,
  the adapter stops before generation and never retries the reservation.
- The [local model adapter](modules/gateway/README.md#bind-a-workload-to-an-application)
  can bind a verified workload to one registered application and environment. The operator
  supplies the token verifier and configures the issuer, audience, subject, client and company.
- The [workload verifier](modules/gateway/README.md#verify-model-workload-tokens-from-a-local-signing-key-snapshot)
  checks signed model access tokens against a local JSON snapshot of public keys supplied
  by the operator. The service reloads keys in the background. When the snapshot expires,
  workload authentication and readiness checks return HTTP 503.
- The [local model service](modules/gateway/README.md#run-a-local-model-service) serves one
  configured deployment on loopback from a TOML file. It connects workload bindings,
  token counting and shared quotas, with liveness and readiness checks and bounded shutdown.
- [Offline image packaging](modules/gateway/README.md#build-a-local-model-service-image)
  prepares a Linux amd64 build context for the local model service. The image runs as an
  unprivileged user and supports a read-only filesystem.
- Operators run the [signing-key publisher](modules/gateway/README.md#publish-model-signing-keys-from-a-realm)
  to fetch public keys over HTTPS from a configured Keycloak realm, once or on a timer.
  Failed updates preserve the previous model service snapshot and its original timestamp.
- The [shared admission helper](modules/gateway/README.md#share-one-provider-slot-across-local-replicas)
  lets cooperating clients take turns using one provider slot through a dedicated Valkey
  store. Set `admission_wait_ms` on each local model service replica to queue ordinary
  and streaming requests before token counting and quota reservation. Omit it to keep
  immediate dispatch.
- The [guide example](examples/README.md#ask-a-question-about-the-local-model-service)
  uses a Python client to ask the local model service to select a reviewed passage.
  The example returns the passage and its source or abstains.
- [Guide evaluation](examples/README.md#compare-model-changes) compares selections and
  abstentions across 16 fixed questions and reports incomplete runs separately.
- [Registration proposals](docs/registry.md#propose-a-registration-for-review) let a team
  request model aliases and an operator select routes. The offline command
  `python -m platformctl registry propose` prints a candidate for the operator to review
  without changing the active registry or granting access.
- [Registry review](docs/registry.md#verify-a-reviewed-addition) checks that a combined registry
  adds exactly one application registration and preserves existing routes. Operators can use
  `registry record` and `registry verify` to detect changes to the three reviewed files.
  The record alone grants no access and does not establish approval.
- `python -m platformctl catalog` checks the approved [read-only server catalog](docs/catalog.md)
  against the release inventory. Each run writes either gateway route resources or an Ada
  `mcp_servers` settings fragment. The command works offline and leaves deployment to the operator.

### Changed

- The [identity database space alert](modules/telemetry/README.md#identity-database-space)
  now uses measured filesystem space. A separate warning reports missing measurements.
  The dashboard still estimates database and WAL usage. On k3d, check the reader's node
  policy and confirm that existing volumes report filesystem statistics.
- The metrics store evaluates the modules' alerting rules, sends alerts to the `alerts` module's
  Alertmanager when it is installed, and reloads its configuration and rules when they change.
- The `telemetry` module needs the `traces` module: settings that enable `telemetry` must enable
  `traces` too. Its gateway policy `metrics-labels` is replaced by `telemetry`, which holds both
  the metrics label and the tracing settings.
- The `telemetry` module also needs the `logs` module: settings that enable `telemetry` must
  enable `logs` too.
- The `traces` module's `local` profile limits what the trace store takes in (7,500 bytes a
  second, a 4 MiB burst) and compacts each block at most twice, so 72 hours of traces fit its
  volume on storage that does not enforce a claim's size; spans past the limit are refused. The
  trace store cuts blocks every 5 minutes instead of every 30 seconds.
- The `telemetry` module's access log is a policy of its own, `telemetry-access-log`, on the
  gateway's listener; its `telemetry` policy keeps the metrics and tracing settings.

- The `identity` module runs Keycloak in production mode: two replicas on a two-instance
  PostgreSQL database, with a disruption budget and network policies per workload. It now needs
  the `postgres-operator` module. Data from the earlier development-mode version is not carried
  over; its README gives the upgrade steps.
- `auth.<domain>` and `mcp.<domain>` are served with certificates from the `platform` issuer
  instead of a hand-made default certificate. The `identity` and `gateway` modules now need the
  `cert-manager` and `certificates` modules, and workstations must trust the new CA (the
  certificates module's README, "Upgrading from a hand-made certificate").
- The install objects wait until cert-manager resources and Helm releases report ready for their
  current spec before starting the modules that need them. This needs Flux 2.5 or later.
- The metrics, log and trace stores' and Keycloak's network policies admit the `dashboards`
  module's Grafana, each on one port: the stores' query ports and Keycloak's HTTP port.
- The `identity` module's network policies admit the `telemetry` collector to Keycloak's management
  port (9000) and each database instance's metrics port (9187), and to nothing else.
- The `telemetry` collector's health guard keeps label keys per job: each job's series carry only
  the keys listed for that job, not the union of every job's.
- The settings gain a required `[slo]` table: the `availability` and `latency` targets and the
  `latency_seconds` threshold, one of the gateway's histogram bounds. A settings file without it
  is refused; copy the table from `config/platform.example.toml`, then apply the values before the
  install objects.
- The settings gain a required `[limits]` table: `user_requests_per_second`, `user_burst`,
  `company_requests_per_second`, `company_burst` (each company's at least the user's) and
  `message_bytes`. A settings file without it is refused; copy the table from
  `config/platform.example.toml`, then apply the values before the install objects.
- The gateway's service-level objectives leave out calls its rate limits refused.
- The gateway's limits hold across its replicas: each replica's buckets still shape bursts, and
  the `ratelimit` module's shared count caps each user and company. If that count does not answer,
  calls go on and each replica's buckets are the limit. The `gateway` module now needs the
  `ratelimit` module: settings that enable `gateway` must enable `ratelimit` too.
- The gateway runs two replicas, spread over nodes, with a disruption budget that takes one at a
  time.
- The gateway's acceptance check also asks the `ratelimit` service whether the gateway charged the
  shared count, so it needs that service's HTTP port forwarded (`--ratelimit-url`); it waits the
  retry time a refusal gives, up to a minute.
- Grafana no longer fetches plugin signing keys from outside; it uses the ones built in. Importing a
  dashboard by its grafana.com number or address no longer works: paste its JSON instead. On an
  existing install, connections opened before the update may stay open until the changed workloads
  restart.
- The telemetry collector finds the gateway's proxies by DNS and no longer reads the Kubernetes
  API: its pod-reading Role and RoleBinding are removed and its service account token is not
  mounted. It reaches only the cluster's DNS, the gateway's metrics port, the stores, Keycloak, the
  identity database's instances and the rate-limit service; any other connection it opens is
  refused.
- After this update, a company identity provider, an alert receiver or a package mirror on a
  private address, or on a port other than 443, is refused until you add an egress rule for it in
  your profile (decision record 0019). Give alert receivers as `https://` addresses on the default
  port.
- `unknown` is no longer a company name: `modules/identity/admin/companies.py` refuses it, and so
  does the `company` user attribute, since the gateway's metrics, traces and access log label a
  call without a company `unknown`. Run `companies.py prepare` again on an installed realm; the
  identity module's README ("Changes to an existing realm") says how to move a company already
  linked under that name.
- The settings refuse a `cluster.domain` that is, contains or lies under `svc.cluster.local`, the
  cluster's service names.

### Fixed

- A timeout during admission now reports wait expiry if the caller's deadline has passed.
  An earlier store timeout still reports a store failure.
- The `telemetry` collector batches traces by size (at most 3 MiB) instead of by count, so a batch
  always fits the trace store's 4 MiB message limit. A larger batch was refused and its spans lost.
- The trace store check (`modules/traces/tests/store_acceptance.py`) reports an answer cut off
  before its announced length, or one that is not HTTP, as "cannot read it" for that path
  instead of stopping with a traceback.
- The `telemetry` collector's guard for the gateway's metrics no longer drops a whole scrape that
  holds a summary. The guard failed on a summary's data points, and every gateway metric in that
  scrape was lost with them.
- The `identity` module's database limits its write-ahead log, whose defaults could fill the 1 GiB
  volume it shares with the data: `max_wal_size` 256 MB, `min_wal_size` 80 MB, `wal_keep_size`
  128 MB and `max_slot_wal_keep_size` 256 MB, budgeting half the volume for the log. A replica
  more than 256 MB behind loses its slot instead, and is rebuilt with `admin/replica.py`.

### Security

- The `mcp` realm's built-in `admin-cli` client no longer accepts the password grant, so no client
  of the realm issues a token for a password alone. A realm installed earlier keeps the old setting
  until the command in the identity module's README ("Changes to an existing realm") is run.
- A network policy on the gateway's pods lets only the telemetry collector read their metrics
  port; the listener and the readiness port stay open inside the cluster as before.
- With the `telemetry` module, the gateway's console access log no longer records a request's
  query string, the MCP resource URI or error texts, any of which may hold a token or key.
- The telemetry collector's trace guard empties each span's status message and removes the
  `error` and `mcp.error.message` attributes (keeping `error.type`): the gateway writes a refused
  call's error there, and it names the resource asked for, query string included. The guard also
  reaches nested trace attributes now, as the log guard does.
- Without the `telemetry` module too, the gateway's console access log no longer records a
  request's query string, the MCP resource URI or error texts: the `gateway` module now has its own
  access-log policy, which the `telemetry` module replaces per listener with the same fields and
  the export to its collector (decision 0012).
- The gateway and its backends use mutual TLS (decision 0020). The `certificates` module adds a
  second CA, the `platform-internal` issuer, limited to cluster service names; the gateway presents
  a client certificate from it, and the `mcp-test` server is reachable only through a TLS sidecar
  that accepts that certificate alone and takes up renewed certificates without a restart.

[Unreleased]: https://github.com/cristiangirlea/adanext-platform/commits/main
