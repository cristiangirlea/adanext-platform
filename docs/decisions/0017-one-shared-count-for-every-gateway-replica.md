# 0017: One shared count for every gateway replica, and a second replica

**Status:** Accepted. Supersedes in part [0016](0016-gateway-limits-per-user-and-company-in-each-replica.md)
(its buckets local to each replica, and the limits per replica).

## Context

Decision 0016 limits each user and each company with token buckets in each gateway replica. With
one replica that is exact; with two, each replica counts on its own, so a user may send twice the
limits. The gateway still ran one replica, so a restart or a node drain stopped every client.
Decision 0008 puts the shared counts in a rate-limit service backed by an in-memory store, so any
replica can serve any call.

The pinned gateway calls a rate-limit service over gRPC. It sends, for each call, a list of
descriptors (here: the user, and the company) and the service counts each one in its store for a
window. What this setup does was measured on the pinned versions before it was written down:

- **The local buckets come first.** A call that a replica's own bucket refuses never reaches the
  service, and spends nothing shared.
- **The service charges every descriptor of every check, refused or not.** A user over the shared
  user limit, but within one replica's bucket, still spends a little of the company's count.
- **A refusal by the service looks like a local one:** on an MCP route, 200 with JSON-RPC error
  `-32003` and `retryAfterSeconds`, and `reason="RateLimit"` in the metrics.
- **Fail open serves calls when the service, or its store, does not answer**, with only a warning
  in the gateway's log. Fail closed answers those calls with 500 and `reason="RateLimit"`, which
  the objectives leave out (decision 0016), so a broken count would refuse users unseen.
- **A session started on one replica continues on the other**, since the controller gives every
  replica the same key for session ids, and a user limit held across two replicas.

## Decision

- **A new module, `ratelimit`, runs the service and its store** in namespace `ratelimit`: one
  service replica and one store replica. The store holds counters only, nothing on disk, capped
  in memory. Only the gateway's pods reach the service, and only the service reaches the store.
- **The gateway's policy keeps its local buckets and adds the shared count** (`global`, domain
  `mcp`) with two descriptors: `user` from `jwt.sub` and `company` from `jwt.company`.
- **The shared windows are one minute**, holding a minute of sustained calls plus one burst:
  `requests_per_second × 60 + burst`, from the same `[limits]` settings. So one setting still
  says what a user and a company may send, whatever the number of replicas. The local buckets
  shape bursts in each replica; the minute caps the total across them.
- **Fail open.** If the shared count does not answer, the replicas keep to their own buckets. Users
  keep working, with limits per replica for the outage. The service's health check fails while
  its store does not answer, and while it is not ready the telemetry module's `RateLimitDown` says
  the limits are per replica.
- **The gateway runs two replicas**, spread over nodes where there are several, with a disruption
  budget that drains one at a time.

## Consequences

- **The limits hold across replicas**, within one window. A fixed minute lets a client send up to
  twice a window across the turn of a minute; the local buckets still bound each burst.
- **A shared refusal still costs the company a little.** A user refused by the shared user count
  keeps spending the company's count, at most at the user's own rate in each replica: the local
  bucket refuses the rest before the service.
- **Every call the buckets let through waits for one more round trip**, to the service and its
  store. A slow count makes the gateway slow, which the latency objective shows.
- **An outage of the count weakens the limits, not the gateway.** Calls go on with limits per
  replica. While the service is not ready an alert says so; a gateway that cannot reach a ready
  service only logs a warning per call.
- **The store is one replica and loses its counts on a restart**, at most one window's. An update
  stops it before its replacement starts, so two stores never split the counts. The `cloud`
  profile is to replicate it, as decision 0008 says. The service is stateless and scales by
  replicas alone.
- **Two gateway replicas cost a second pod in `local`**, within what k3d runs for free. An
  autoscaler, and quotas per period (not per minute), are left for later layers.
