# 0010: A module gets its cloud profile once it can be tested on a managed cluster

**Status:** Accepted. Supersedes the part of 0001 that gives every module a cloud profile from the
start.

## Context

0001 gives every module a `local` and a `cloud` profile. A cloud profile can only be tested on a
managed cluster, and those come with their own layer, after the parts that run locally. Requiring
a cloud profile from the first version of a module means writing manifests nobody can run.

## Decision

- Every module has a `local` profile; the lint refuses a module without one.
- A module adds its `cloud` profile once it can be tested on a managed cluster. Once listed in
  `module.toml`, the cloud profile is checked and rendered like any other.
- A module's README says whether it has a cloud profile yet.

## Consequences

- The `local` profile of every layer ([architecture.md](../architecture.md#layers)) comes first.
- Choosing `profile = "cloud"` in the settings is refused while an enabled module has no cloud
  profile, so a half-ready platform cannot be installed on a managed cluster by mistake.
