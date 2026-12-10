# 0003: One gateway, Streamable HTTP, OAuth 2.1

**Status:** Accepted

## Context

MCP has two standard transports. stdio starts one server process per client; Streamable HTTP lets
many clients share one server. Shared servers need one place for sign-in, permissions, limits and
audit.

## Decision

Every client reaches every server through one gateway over Streamable HTTP, following the MCP
authorization specification (OAuth 2.1, PKCE, RFC 9728 protected resource metadata). Clients are
sent straight to the identity provider for sign-in, so the issuer they see is the one that signs
their tokens (RFC 9207). Agent-to-agent and model traffic join the same gateway later. stdio stays
inside a client or a workstation only; a stdio server behind the gateway still runs one process per
session, so shared servers serve HTTP themselves.

## Consequences

- One process per server, however many clients use it.
- Sign-in, permissions, limits and audit live in one layer instead of in every server.
- Clients that cannot do OAuth need a pre-registered client or a workstation gateway.
