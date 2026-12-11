# 0016: The gateway limits each user and each company, counted in each replica

**Status:** Accepted; superseded in part by [0017](0017-one-shared-count-for-every-gateway-replica.md)

## Context

Without limits, one client can send as much as the gateway takes. That can be a script in a loop,
an agent that retries at once, or a stolen token. Every other user then waits, and so does every
backend behind the gateway. The platform serves many companies with thousands of users, so a
limit on all traffic together would let one company crowd out the rest. A large request is
another risk: the gateway holds an MCP request in memory whole to read it.

The pinned gateway offers two kinds of request limit:
- **A local limit:** a token bucket in each replica, keyed by a CEL expression such as `jwt.sub`.
- **A global limit:** a call to a separate rate-limit service that counts for all replicas.

It holds a request, and a tool answer sent as one JSON reply, in a buffer of a set size, and refuses
what does not fit.

## Decision

- **One policy on the whole Gateway, `mcp-limits`.** It holds two local limits:
  - one keyed on the user (`jwt.sub`), checked first;
  - one keyed on the company (`jwt.company`), for all of its users together.

  Each limit is a sustained number of requests a second, with a burst on top. The policy also sets
  the gateway's buffer, and so the largest MCP message: a larger request is refused with 413, a
  larger tool answer sent as one JSON reply fails with 500. The settings keep it at 1 MiB or more so
  ordinary tool answers fit. All five numbers are the settings'
  `[limits]`. A company's limit may not be smaller than a user's.
- **The token check runs before the limits.** So every counted call has its user and company. A
  call without a valid token is refused before it charges any bucket, and cannot fill another
  user's.
- **The buckets are local to each replica.** There is no rate-limit service yet.
- **A refused call is seen by its reason.** On an MCP route the gateway answers most of them 200:
  a JSON-RPC error, or a tool result marked `isError` for a `tools/call`; only a request without a
  JSON-RPC id gets 429. Status-based panels miss them. The telemetry module records the share of each
  company's calls that the limits refuse, from `reason="RateLimit"`, and warns when it stays above
  10%. The gateway dashboard shows those calls per company.
- **The service-level objectives leave a refused call out**, neither good nor bad. The platform
  did not fail it, so it is no error. Counting it as good would let a client retrying in a loop
  bury real failures among thousands of refusals, under the burn-rate alerts' thresholds. And the
  gateway reads a refused request's body to answer it, so a slow upload refused late would spend
  the latency budget. Decision 0015's objectives otherwise stand.

## Consequences

- **With more than one replica, a user may get up to the limits times the number of replicas.**
  The settings say the limits are per replica. A shared count, and with it exact limits, needs a
  rate-limit service and a store for its counts. That comes with high availability, which brings
  the second replica.
- **One number fits every company.** Limits per company tier, or per tool, need a way to say which
  company is on which tier. They are left for when a company asks.
- **A client mostly sees a JSON-RPC error or a tool error with the time to wait, not a 429**, so only
  MCP clients that read it back off on time. The limits still protect the gateway from those that do not.
- **Changing a limit is a settings change.** `make values`, then Flux applies it.
