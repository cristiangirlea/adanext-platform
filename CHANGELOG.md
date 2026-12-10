# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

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

### Changed

- The `identity` module runs Keycloak in production mode: two replicas on a two-instance
  PostgreSQL database, with a disruption budget and network policies per workload. It now needs
  the `postgres-operator` module. Data from the earlier development-mode version is not carried
  over; its README gives the upgrade steps.

[Unreleased]: https://github.com/cristiangirlea/adanext-platform/commits/main
