# 0026: Decide each tool request from a synced directory

**Status:** Accepted. Implements the directory cache of
[0004](0004-tokens-checked-locally-exchanged-for-backends.md) and the staleness limit of
[0009](0009-suspension-offboarding-emergency-access.md) for MCP tools.

## Context

Group rules were enforced by a command that writes each user's tools into a gateway policy. It
covers a few dozen users, stops when the operator's terminal does, and every change rewrites a
policy on every replica. A group list in the token (0023) describes the time of sign-in, so it
cannot take access away. The pinned gateway can ask a service about each request, before anything
reaches the MCP server, and use the answer in its tool rules.

## Decision

- **A service of the platform's own answers for each request.** The gateway sends the server's
  name, the verified company and subject, the method and the tool. The service answers with the
  exact tools that caller may use on that server.
- **One rule covers listing and calling:** the tool must be in the answer. A refused answer, a
  malformed one, or none at all leaves nothing to match, so the request is refused.
- **The directory is a snapshot in memory.** Each replica reads the realm's enabled users and
  groups every 20 seconds and replaces the snapshot whole. It refuses every question once the last
  complete read began more than 90 seconds ago. Each list is read in one request, since a list read
  in pages can lose a member of a denied group while it changes.
- **A user who changed is read again alone.** The groups are read one after the other, so a user who
  moves between two denied groups can be missing from both. Anyone whose groups differ from the last
  read is looked up in one query, which cannot miss a group. After a start there is no last read, so
  the service reads everything twice first. One case remains: a user who joins a denied group and moves
  to another one while the next read runs looks unchanged, and keeps the old access until the read
  after it. Closing it would take one query for every user in every read.
- **Rules and suspended companies are a ConfigMap of the operator's.** They are read again with
  every sync, and also apply while the identity server is down. A file that cannot be read refuses
  every question, since it may hold a new deny.
- **A user in another company's group gets nothing,** and only that user: one mistake must not
  close the platform for everyone.
- **Servers opt in,** each with two policies that `admin/policy.py` prints.
- **The program is one standard-library file** on the pinned Python image, mounted from a
  ConfigMap, so there is no image of the platform's own to publish and trust.

## Consequences

- A removed membership, a disabled account or a new rule takes effect within about 20 seconds plus
  the time of one read, and for a rule also the kubelet's delay in updating a mounted ConfigMap,
  usually under a minute. Suspension is therefore not yet immediate as 0009 asks.
- When the identity module stays down for more than 90 seconds, protected servers close.
- Every request to a protected server waits for one question inside the cluster. The gateway gives
  up after two seconds.
- Service accounts are not in the realm's user list, so they get no tools on a protected server.
- Resources and prompts of a protected server are closed, since the rules name tools only.
- The question travels unencrypted inside the cluster, like the gateway's reads of the signing
  keys. Network policies admit only the gateway.
