# 0006: Built for thousands of users

**Status:** Accepted; superseded in part by [0011](0011-signing-keys-refreshed-on-a-timer.md)

## Context

The platform targets thousands of users across many companies, while the `local` profile runs on
one machine. Choices that work for one user (one replica, in-memory state, a call to the identity
provider per request) fail at that size.

## Decision

- **Interchangeable gateways.** Any gateway replica serves any request; the state the platform
  needs lives outside the gateway (0008).
- **Replicas everywhere.** In the `cloud` profile every component runs as replicas with resource
  requests, an autoscaler and a disruption budget. Stateful parts (identity, databases, the
  rate-limit store) are replicated with backups.
- **Little on the request path.** A request is checked locally: token, deny list (0009) and
  permissions against cached data. It makes no call except to the chosen backend, plus
  bounded exceptions: the identity provider in the cases 0004 lists (a key rotation or an
  exchange-cache miss), and the shared rate-limit check (0008). Audit records are written
  asynchronously through a local buffer that is flushed every second, so a replica crash loses at
  most the last second of ordinary records (emergency access is recorded durably first, 0009); a
  call that must not happen without its audit record is refused while the buffer cannot be
  flushed.
- **Limits for everyone.** Every user, team, department and company has rate, size and quota
  limits, so one cannot exhaust the platform for the rest.
- **Observability that stays affordable.** Metrics are labelled by company and team at most. Users
  appear in logs, traces and audit, which are built for many distinct values, never as a metric
  label.
- **Measured numbers.** Load tests with stated targets (concurrent users, requests per second,
  99th-percentile latency) run against the `cloud` profile. A release names only numbers it has
  measured.

## Consequences

- Each module's README states how it scales and what limits it.
- The `local` profile keeps single replicas to stay free; the same manifests scale through the
  `cloud` profile's settings.
