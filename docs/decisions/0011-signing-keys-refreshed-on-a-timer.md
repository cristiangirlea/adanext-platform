# 0011: The gateway refreshes signing keys on a timer; a new key is published before it signs

**Status:** Accepted. Supersedes the part of 0004 that has the gateway reach the identity provider
for a token with an unknown key id, and the part of 0006 that counts a key rotation among the
calls on a request's path.

## Context

0004 lists when the identity provider is reached; one entry is "a signing-key rotation (a token
with an unknown key id)", which assumes the gateway fetches the signing keys again when it meets a
key id it has not seen. The gateway does not: its controller fetches them on a fixed interval
(5 minutes) and never on an unknown key id. A token signed with a key the gateway has not fetched yet is refused
until the next fetch.

## Decision

- The identity provider is reached only at sign-in, refresh, the gateway's timed fetch of the
  signing keys, and an exchange-cache miss. This replaces the list in 0004; the rest of 0004
  stands.
- A signing key is rotated in steps: the new key is published passive, so it signs nothing but
  the gateway fetches it; only after the gateway has had time to fetch it does the key start
  signing; the old key stays published until every token it signed has expired. The identity
  module's README gives the steps and the check for each.
- A key fetch is never on a request's path: of 0006's exceptions to "a request makes no call except
  to the chosen backend", the identity provider remains only for an exchange-cache miss.
- If the gateway gains a fetch on an unknown key id, a new record says so, with a check that proves
  it.

## Consequences

- The gateway's controller fetches the keys every 5 minutes and hands them to the gateway
  replicas, so the load on the identity provider from key fetches is fixed, whatever the traffic
  and however many gateway replicas run.
- A rotation takes at least 20 minutes: at least 10 after publishing the new key before it signs,
  and another 10 before the old key is retired. A key made active too early gets its tokens
  refused until the next fetch, while tokens already signed with the old key still pass; the
  rotation check catches that and the step is reversible.
