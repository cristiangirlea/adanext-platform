# 0023: Include a snapshot of group paths in access tokens

**Status:** Accepted. Supersedes only the statement in [0004](0004-tokens-checked-locally-exchanged-for-backends.md)
that callers' tokens carry no group list.

## Context

A client can use the groups known at sign-in to narrow a list of tools. Departments
and teams can share a name across companies or under different parents. A list of
short names would lose that distinction.

## Decision

The `mcp` scope adds full membership paths to access tokens and introspection.
ID tokens and userinfo omit the claim. A user with no memberships can have no
`groups` claim. Compare paths by whole segments within the verified company.

## Consequences

The token grows with the number and length of paths. Its claims describe the
time of issue. A user can leave a team before the token expires. A snapshot
alone cannot authorize a call. The directory decision in 0004 and suspension
rules in 0009 still apply. The mapper itself grants no access.
