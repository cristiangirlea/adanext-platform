# 0001: Everything is a module with a local and a cloud profile

**Status:** Accepted; superseded in part by [0010](0010-cloud-profile-when-testable.md)

## Context

The platform has many parts (gateway, identity, observability, certificates and more) that must
run on one machine for development and on a managed cluster in production, without two codebases.

## Decision

Every part is a module: a folder under `modules/` with a `module.toml` (what it needs, provides
and reads) and one Kustomize directory per profile. `local` is required and costs nothing (k3d,
a local CA, free components); `cloud` targets a managed cluster. A profile changes manifests only;
no code branches on it. `platformctl lint` enforces the contract ([../modules.md](../modules.md)).

## Consequences

- A module can be developed and tested end to end on one machine before it reaches a cloud.
- Install order follows from `needs`; adding a module never edits another.
- A component without a free local equivalent needs a local stand-in before its module lands.
