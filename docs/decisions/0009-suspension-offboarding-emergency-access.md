# 0009: Suspension, offboarding and emergency access

**Status:** Accepted

## Context

Short token lifetimes bound how long a revoked session lasts, but sometimes access must end at
once: a user leaves, an account is compromised, a company stops paying or asks to leave. Platform
operators may also need to look into a company's data during an incident.

## Decision

- **Suspension takes effect immediately.** A deny list of suspended users and companies is
  published to every gateway replica and checked locally on each request, before any routing. It
  also invalidates cached exchanged tokens (0004) for those subjects. Calls already in flight for
  a suspended subject are ended. A replica that has not received the deny list for longer than a
  fixed staleness limit refuses every request until it has, so a cut-off replica fails closed.
  Revoking the sessions in the identity provider follows.
- **Leavers.** Removing a user from the company's provider or directory suspends them on the next
  sync. The provisioning layer makes that sync happen within minutes.
- **Offboarding a company.** The company is suspended, its data is exported on request, and then
  every module and backend deletes that company's data, each confirming deletion. The audit
  records of the deletion are kept for the retention period.
- **Emergency access.** Platform operators have no standing access to a company's data. Access in an
  incident is requested for one company, for a limited time and with a stated reason. It is
  approved by a second operator, recorded in that company's audit log, and visible to the company's
  administrators. The record is written durably before access is granted, never through the
  buffered path ordinary requests use (0006).

## Consequences

- The deny list is small, cached and checked locally, so it costs nothing per request.
- Every module that stores company data has a "delete this company" path, tested like any other.
- Operators work with the same scoped audit as everyone else.
