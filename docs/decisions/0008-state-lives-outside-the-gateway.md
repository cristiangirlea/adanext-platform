# 0008: State lives outside the gateway

**Status:** Accepted

## Context

Gateways must be interchangeable for the platform to scale out (0006). But some state is
unavoidable: a server asking the client something during a call (elicitation, sampling), long
calls that run as tasks, clients on the 2025 protocol that keep a session, and the counters behind
rate limits and quotas.

## Decision

- **Within one call:** a server that needs the client's input during a call (elicitation,
  sampling) asks for it in one of two ways, and neither needs a replica to hold anything:
  - On the 2026 protocol there is no session: the server ends the call with a request for input,
    and the client sends the call again with its answer. Whatever the server needs to continue
    travels in that request, so any replica can forward it.
  - On the 2025 protocol the question goes out on the call's own response stream and the answer
    comes back as a separate request, which may reach any replica. The routing data in the session
    id (below) sends it to the backend instance that is waiting for it.
- **Long-running tasks:** the backend that runs a task keeps its state (in its own shared store),
  keyed by the task id. Any gateway replica can forward a later request for that task.
- **2025-protocol sessions:** the gateway issues session ids that carry their own routing data,
  encrypted with a key all replicas share. Any replica can serve any request in the session, with no
  session affinity. A backend that keeps per-session state keeps it in a shared store too.
- **A dropped stream** is not resumed by the gateway: the client retries the request, and a backend
  whose operation must not run twice makes it a task (above).
- **Rate limits:** each replica applies a local token bucket for bursts. Limits per user, team,
  department and company are enforced by a shared rate-limit service, backed by an in-memory
  store and replicated in the `cloud` profile.
- **Quotas and cost:** usage events go to a durable store (Postgres), which is the source of truth.
  Quotas are checked against a cached total that is refreshed on a short interval.

## Consequences

- Losing a gateway replica loses only the calls in flight on it.
- The rate-limit service and the usage store are modules of their own, with their own replicas,
  backups and limits.
- A limit can be exceeded briefly between two checks of a cached total. The limits are designed
  for that margin.
