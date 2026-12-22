# adanext-platform

**Problem.** Teams connecting agents to tools need a consistent way to decide who gets access and see what ran.

**Who it’s for.** Platform teams operating shared developer tools and agent gateways.

**When to use it.** Put identity, tool access, and telemetry at the platform boundary so those controls do not have to live in every agent client.

A configurable platform for MCP and agent traffic on Kubernetes: one gateway in front of every
server, sign-in through an identity provider, permissions per group and tool, and observability
across all of it. Every part is a module with a **local** profile (k3d on one machine, free) and, once
it can be tested on one, a **cloud** profile (a managed cluster), chosen by configuration.

The project is at its start: the first layer (one MCP endpoint behind sign-in) has its local
profile, and the other layers land one at a time.

On Windows, [measure local MCP server copies and memory](docs/diagnose-mcp.md) with
`python -m platformctl diagnose-mcp`. Use `--duplicates` for client ownership and private RAM estimates.
Use [memory history](docs/diagnose-mcp.md#compare-memory-over-time) to compare MCP with system
commit and available RAM over time. Both read-only checks work without a cluster.

## How it fits together

[docs/architecture.md](docs/architecture.md) describes the design: the request path, the layers,
many companies with their departments and teams, and scaling to thousands of users. The decisions
behind it are in [docs/decisions/](docs/decisions/).

- **Modules** live in `modules/<name>/`, each with a `module.toml` and one Kustomize folder per
  profile. [docs/modules.md](docs/modules.md) is the contract.
- **Your settings are never committed.** Copy `config/platform.example.toml` to
  `config/platform.local.toml` (git ignores it) and fill it in. Flux fills the manifests'
  `${PLATFORM_...}` placeholders from those settings.
- **Flux** installs the enabled modules from a pinned tag or commit of this repository, each after
  the modules it needs.

## Modules

| Module | What it does |
|---|---|
| [cert-manager](modules/cert-manager/) | Issues and renews the platform's TLS certificates. |
| [certificates](modules/certificates/) | The issuer every module's certificate comes from; a CA of the cluster's own locally. |
| [postgres-operator](modules/postgres-operator/) | The PostgreSQL operator that runs the platform's databases. |
| [identity](modules/identity/) | The OAuth 2.1 and OpenID Connect server every token comes from. |
| [gateway-controller](modules/gateway-controller/) | The gateway's controller and its resource definitions. |
| [ratelimit](modules/ratelimit/) | The shared rate-limit count, so each user's and each company's limits hold across the gateway's replicas. |
| [gateway](modules/gateway/) | The one MCP endpoint; refuses any call without a valid token, and limits each user and company. |
| [access](modules/access/) | Decides which tools each user may see and call, from the realm's current groups and your rules, and records each call first. |
| [mcp-test](modules/mcp-test/) | A test MCP server behind the gateway, for the acceptance check. |
| [metrics](modules/metrics/) | The metrics store; keeps metrics for a bounded time and size. |
| [telemetry](modules/telemetry/) | The collector every signal passes through; labels metrics, traces and logs by company, keeps users out of metrics and secrets out of traces and logs. |
| [traces](modules/traces/) | The trace store; keeps traces for three days. |
| [logs](modules/logs/) | The log store; keeps the gateway's access logs for seven days. |
| [alerts](modules/alerts/) | Sends the platform's alerts to a receiver you choose, with a Watchdog alert that an outside service watches. |
| [dashboards](modules/dashboards/) | Grafana for the platform's operators, signed in through the identity module: the gateway's use and the platform's health. |

## Try it

```bash
cp config/platform.example.toml config/platform.local.toml   # then edit it
make values                                                  # validates, writes .data/platform-values.yaml (git-ignored)
make flux                                                    # validates, writes .data/platform-flux.yaml (git-ignored)
make check                                                   # what CI runs
```

On a cluster that runs Flux, `kubectl apply -f` the two files, values first
([docs/modules.md](docs/modules.md#how-the-modules-and-values-reach-the-cluster) says what they
hold). Each module's README names the Secrets to create before it.

Requirements: Python 3.11+, kubectl, GNU make, bash and Docker (the alerting rules' checks run the
metrics store's promtool in a container).

## Prepare a read-only server catalog

Use [the catalog compiler](docs/catalog.md) to check approved image digests against
a release inventory and generate gateway resources and matching client settings.
The catalog requires an approved description and a structured result contract for each tool.
It runs offline. Enabling per-server audiences requires a separate integration check.

## Check access to a tool

Run [the offline permissions check](modules/gateway/README.md#check-group-permissions-locally)
to see which tools a group rule permits and how removing a membership affects the next decision.
It reads a separate directory file and leaves the deployed gateway unchanged.
For a local installation, a maintainer can also [render an expiring tool policy from
Keycloak](modules/gateway/README.md#enforce-a-local-keycloak-snapshot) for one backend.
[Refresh that policy](modules/gateway/README.md#refresh-a-local-policy-automatically)
for a fixed number of cycles with a separate read-only directory login.

## Check a model route

Use the [offline model registry](docs/registry.md) to list application owners and budgets, or
resolve an approved model alias for one company, application and environment. The command reads
a local TOML file. It contacts no model provider and grants no MCP tool permissions.

With a running [local model service](modules/gateway/README.md#run-a-local-model-service),
try the [Python client and cited guide example](examples/README.md). Ask a question about
the service and get a passage from the guide, a section link and a trace ID, or an abstention.

## Contributing

Read [AGENTS.md](AGENTS.md): it holds the working rules for people and coding agents alike.

## Licence

[Apache-2.0](LICENSE)
