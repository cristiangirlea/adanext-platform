# 0012: The gateway module owns the access log; the telemetry module replaces it per listener

**Status:** Accepted.

## Context

The gateway writes an access log line for each request. Its default fields include the request's
path with its query string, so a client that puts a token or key in a query string has it written
to the console. The telemetry module's access-log policy removed the query, the MCP resource URI
and the error texts, and exported the lines to its collector, but only an installation with the
telemetry module had it.

The gateway uses one access-log policy per request. It takes the policies on the request's
listener first, then those on the whole Gateway, each group oldest first, and keeps the first
access log it finds, with that policy's export. Two modules cannot both write the same policy
object either: each installs and reconciles its own objects.

## Decision

- The gateway module has an access-log policy on the whole Gateway: the console only, in the OTel
  field set, with the caller's company, without the query string, the MCP resource URI and the
  error texts. Every installation has it.
- The telemetry module has its own access-log policy on each listener of that Gateway, with the
  same fields and an export to its collector. It replaces the gateway module's for every request
  on that listener; a request that matches no listener keeps the gateway module's.
- No other module sets an access log. A test renders every module's profiles and checks that the
  gateway module has one access log on the whole Gateway, that the telemetry module has one per
  listener of that Gateway with the same fields and exactly the export, and that no other module
  has one.

## Consequences

- Removing the query string no longer depends on installing the telemetry module.
- The fields are written in two places. A test fails when they differ, so a change to what is
  removed is made in both modules in one change.
- A listener added to the gateway module's Gateway needs its telemetry policy in the same change;
  the telemetry module's test fails until it has one.
