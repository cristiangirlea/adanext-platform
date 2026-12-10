# 0004: Tokens are checked locally and exchanged for backends

**Status:** Accepted; superseded in part by [0011](0011-signing-keys-refreshed-on-a-timer.md)

## Context

Every request carries a bearer token. Asking the identity provider about each one would put it on
every request's path. Forwarding the caller's token to backends would let any backend replay it
against any other. With thousands of users in nested groups, tokens must also stay small.

## Decision

- **Local checks.** The gateway checks each token itself: signature against cached signing keys,
  issuer, audience (the gateway's resource URL), expiry, scope and company (0007). The identity
  provider is reached only at sign-in, refresh, a signing-key rotation (a token with an unknown
  key id) and an exchange-cache miss (below). This list is the one the other records refer to.
- **Short lives.** Access tokens are short-lived; refresh tokens are bounded by idle and maximum
  lifetimes. Immediate suspension does not wait for them (0009).
- **Exchanged, then cached.** A backend never receives the caller's token. The gateway exchanges it
  (RFC 8693) for a token whose audience is that backend and which names the issuer, subject,
  company, scope and calling client, plus the user's groups as the directory resolves them at
  exchange time (below). Every exchanged token expires no later than the caller's token it
  was exchanged from. The exchanged token is cached per (issuer, subject, company, audience,
  scope, client). A cached token is reused only while it expires no later than the caller's
  current token, and is dropped when the user's membership changes or the user is suspended
  (0009). So a narrowly scoped client never receives a token minted for a broader one, and the
  exchange costs one call per user, backend and token lifetime, not one per request.
- **Membership from the directory, not the token.** Permission decisions take a user's groups
  from a directory cache synced from the identity provider, resolved through the hierarchy
  (team → department → company), never from a list in the caller's token. Callers' tokens carry
  no group list, so deep hierarchies never bloat them, and a deny can never be lost to a truncated
  list. A backend that makes its own decisions reads the groups from the exchanged token, which
  the gateway rebuilds when membership changes.

## Consequences

- Token checks scale with gateway replicas, not with the identity provider.
- Each backend checks a token meant only for it.
- A membership change reaches the gateway at the next directory sync, without waiting for every
  user's token to refresh.
- The exchange cache is per replica and bounded in size; a cold replica makes one exchange per
  active user and backend.
