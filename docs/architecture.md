# Architecture

adanext-platform puts every MCP server, agent and model a group of people use behind one front
door, with one sign-in, per-group permissions and one view of what happened. It is built to serve
**thousands of users** on a managed cluster, and to run on one machine for free with the same
manifests. The decisions behind each part are in [decisions/](decisions/).

## The request path

```
client (a coding assistant, an agent, a browser)
   │  Streamable HTTP + OAuth 2.1 bearer token
   ▼
gateway ── checks locally: token (cached signing keys), company, deny list, permissions
   │       (cached directory) ── shared rate-limit check ── audit ── routes by the
   │       Mcp-Method / Mcp-Name headers
   │  a token exchanged for that backend's own audience, cached per user, backend, scope and client (never the caller's token)
   ▼
MCP servers · agents (A2A) · models ── each keeps its own companies' data apart
```

Tokens are short-lived JWTs that every gateway replica checks against cached signing keys, and
exchanged backend tokens are cached for their lifetime. So the identity provider is reached only at
sign-in, refresh, the gateway's timed fetch of the signing keys (a new key is published before it
signs) and an exchange-cache miss
([0004](decisions/0004-tokens-checked-locally-exchanged-for-backends.md),
[0011](decisions/0011-signing-keys-refreshed-on-a-timer.md)). The platform's identity
provider brokers every company's sign-in and sets the company claim
([0007](decisions/0007-identity-binds-the-company.md)).

## Layers

| Layer | Modules (as they land) | Its job |
|---|---|---|
| Access | gateway, workstation gateway, identity, federation, permissions | Who may call what |
| Visibility | observability, audit, health | What happened, and whether it is healthy |
| Protection | limits, catalog, safety, certificates, network, secrets, supply chain | What may never happen |
| Operation | quotas, onboarding, agent and model traffic, backup, tests, upgrades, availability, staging, cloud | Running it for years |

## How it is put together

- **Modules** are the unit of everything: a folder with a `module.toml` and one Kustomize directory
  per profile ([modules.md](modules.md)). A module declares what it `needs` and `provides`, so the
  install order follows from the declarations.
- **Profiles** switch the whole platform between `local` (k3d, a local CA, free components) and
  `cloud` (a managed cluster, managed certificates and secret stores). Code never branches on the
  profile; a profile only changes manifests.
- **Settings** are a user's own file, never committed. `platformctl` validates them against the
  schema and the modules present, and renders the values Flux substitutes into the manifests.
- **Flux** installs the enabled modules from a pinned tag or commit of this repository, one Flux
  Kustomization per module, ordered by `needs`; `platformctl flux` writes them.
- **platformctl** is the one tool: a Python package with one file per concern, standard library
  only, so every check runs without installing anything.

## Built for thousands of users

These hold for every module, and each module's README says how it meets them:

- **Interchangeable gateways.** Any replica serves any request. What must persist lives outside the
  gateway: task state in backends, 2025-protocol sessions in encrypted session ids any replica can
  read, and rate-limit counters in a shared service
  ([0008](decisions/0008-state-lives-outside-the-gateway.md)).
- **Horizontal scaling everywhere.** Each component runs as replicas with resource requests,
  an autoscaler and a disruption budget in the `cloud` profile; nothing relies on one pod.
- **Identity off the hot path.** Local token checks with cached keys and a cached directory for
  nested groups; the identity provider runs replicated on Postgres and is reached only at
  sign-in, refresh, the timed fetch of the signing keys and an exchange-cache miss (0004, 0011).
- **Tenants.** Many companies share one platform; see "Companies, departments and teams" below.
- **Bounded cost per request.** Rate, size and quota limits per user, team, department and
  company; no unbounded fan-out.
- **Observability that scales with traffic.** Metrics, logs and traces go through an OpenTelemetry
  Collector to storage chosen in settings, with sampling and retention limits. Metrics are
  labelled by company and team at most; users appear in logs, traces and audit.
- **Immediate suspension.** A deny list of suspended users and companies is checked locally on
  every request ([0009](decisions/0009-suspension-offboarding-emergency-access.md)).
- **Measured, not assumed.** Load tests with explicit targets (concurrent users, requests per
  second, latency at the 99th percentile) run against the `cloud` profile before a release says it
  supports a number.

## Companies, departments and teams

The platform serves many companies at once ([decisions/0005](decisions/0005-tenancy.md)):

```
platform
 └─ company (tenant)          its own sign-in (SSO), admins, quotas, audit and data
     └─ department            nested groups, as deep as the company needs
         └─ team
             └─ user          belongs to one company; may be in several groups within it
```

- **Isolation between companies is absolute.** A token names exactly one company; the gateway
  refuses any call that would reach another company's servers, data, audit or metrics. A user who
  works for two companies has two accounts.
- **Each company brings its own identity provider**, brokered by the platform's identity provider,
  which sets the company from the federation link a platform administrator made, never from an
  email domain ([0007](decisions/0007-identity-binds-the-company.md)). Companies without one use
  the platform's own accounts.
- **Permissions follow the hierarchy.** A rule granted to a department applies to its teams and
  users; a narrower rule can deny. Roles are defined once per platform (`viewer`, `member`,
  `admin`) and granted per company, department, team or user.
- **Delegated administration.** Platform administrators manage companies; a company's
  administrators manage its departments, teams, users, servers and rules, and see only their own
  company.
- **Limits, quotas and cost roll up**: per user, per team, per department, per company, each
  bounded by the level above.
- **Audit and observability are scoped by company.** Audit records, logs and traces carry
  company, department, team and user; metrics carry company and team only, so their cost does not
  grow with the number of users.
- **Suspension** takes effect on the next request; a leaver is suspended at the next directory
  sync, and a departing company's data is exported and then deleted module by module. Operators
  reach a company's data only through recorded, time-limited emergency access
  ([0009](decisions/0009-suspension-offboarding-emergency-access.md)).

## What stays out of this repository

A user's settings (domains, hosts, addresses), secrets, and any deployment's own overlays. They
live in the user's own, private repository or machine, which consumes a tagged release of this one.
