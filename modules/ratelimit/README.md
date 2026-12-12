# ratelimit

The shared rate-limit count, in namespace `ratelimit`. Each gateway replica keeps its own buckets
for bursts, so with two replicas a user could send twice the limit. Before a call that its own
buckets let through, each replica therefore asks this service, which counts every user and every
company once for all replicas
([decision 0017](../../docs/decisions/0017-one-shared-count-for-every-gateway-replica.md)).

The service speaks the gRPC rate-limit protocol the gateway calls (`envoyproxy/ratelimit`, pinned
by commit and digest). It keeps its counts in an in-memory store (Valkey `9.2.2`, pinned by digest).

## What it installs

- Deployment `ratelimit`, one replica: the service.
  - Its limits come from ConfigMap `ratelimit-config`, filled from the settings' `[limits]`. For
    each user and each company, a one-minute window holds a minute of sustained calls plus one
    burst: `PLATFORM_LIMITS_USER_PER_MINUTE` and `PLATFORM_LIMITS_COMPANY_PER_MINUTE`. A new
    limit changes the pod template, so the service restarts with it.
  - It reads its configuration once at start, ignoring hidden files: a ConfigMap volume also
    holds each file in a hidden folder, and read twice, the domain is a duplicate and the service
    refuses every check.
  - Its health check (`/healthcheck` on 8080) fails while the store does not answer. So a service
    that cannot count leaves its Service, and the gateway keeps to its own buckets.
  - It runs as a non-root user with a read-only root filesystem and no capabilities, with requests
    and a memory limit, and without a service account token.
- Service `ratelimit` (gRPC, port 8081), which the gateway module's policy names. ReferenceGrant
  `agentgateway-ratelimit` lets that policy, in `agentgateway-system`, name it.
- Service `ratelimit-metrics`, headless: the telemetry collector's health job `ratelimit` scrapes
  every ready replica's metrics (port 9090) through it.
- Deployment `ratelimit-store`, one replica: Valkey.
  - It holds counters only, each for its window. Nothing is written to disk, and it is capped at
    64 MiB, evicting the least recently used counters when full. A restart loses at most one
    window's counts.
  - An update replaces it (`Recreate`), never running two: each would keep counts of its own.
    Meanwhile the gateway fails open.
  - It runs as a non-root user with a read-only root filesystem and no capabilities.
- NetworkPolicies:
  - `ratelimit`: only the gateway's pods reach the service, and only the telemetry collector
    reads its metrics. The service reaches only the cluster's DNS and its store.
  - `ratelimit-store`: only the service reaches the store, and the store reaches nothing. Its
    keys name users and companies.

## How the counts work

- **The gateway's own buckets come first.** A call they refuse never reaches the service
  (measured), so a user far over the limit is stopped in the replica and spends nothing shared.
- **The service then counts the call twice:** once for the user (`jwt.sub`) and once for the
  company (`jwt.company`).
  - It counts every descriptor of every check, including a call it refuses (measured). So a user
    over the shared user limit, but within one replica's bucket, still spends a little of the
    company's count. Each replica's bucket bounds that to one bucket per replica.
  - A token without `company` is counted for the user only.
- **A refused call** gets the same answer as one refused by a replica's bucket: on an MCP route,
  200 with JSON-RPC error `-32003` and `retryAfterSeconds`, `x-ratelimit-*` and `retry-after`
  headers, and `reason="RateLimit"` in the gateway's metrics (gateway module README).
- **The windows are fixed minutes.** So a client can send up to twice a window's count across the
  turn of a minute. The replicas' buckets still shape each burst.
- **Fail open.** If the service, or its store, does not answer, the gateway lets the call through
  and keeps to its own buckets (measured): the limits then hold per replica, not shared. While
  the service is not ready, the telemetry module's `RateLimitDown` says so. While it is ready but
  the gateway serves calls and the service counts none (a removed ReferenceGrant, a changed network
  policy, a policy whose reference does not resolve), `RateLimitUnreachable` says so, and the
  gateway logs a warning per call.

## Scaling

- The service is stateless: more replicas only need `replicas` raised.
- The store is one replica; the `cloud` profile is to replicate it (decision 0008).

## Enabling it

The gateway module needs this one, so settings that enable `gateway` must enable `ratelimit` too;
`make values` refuses them otherwise, naming the module. Upgrading from a version without it: add
`"ratelimit"` to `modules.enabled`, then run `make values` and `make flux` again.

## Values

- `PLATFORM_LIMITS_USER_PER_MINUTE` and `PLATFORM_LIMITS_COMPANY_PER_MINUTE`: each window's count,
  computed from the settings' `[limits]` by `make values` (`docs/modules.md`).

## Tests

[tests/acceptance.py](tests/acceptance.py) checks an installed service from a port-forward, after
at least one call through the gateway:

- its health check answers OK, which needs the store too;
- the limits it loaded for a user and a company equal the settings';
- it has answered the gateway.

It reads the limits by asking for a count under the key `_acceptance`, which no user or company can
have, so it spends nobody's allowance.

```sh
kubectl -n ratelimit port-forward deployment/ratelimit 8080:8080 9090:9090
python modules/ratelimit/tests/acceptance.py
```

The expected limits come from `--user-per-minute` and `--company-per-minute`, else `[limits]` in
`config/platform.local.toml`. `RATELIMIT_URL` and `RATELIMIT_METRICS_URL` change the addresses.
