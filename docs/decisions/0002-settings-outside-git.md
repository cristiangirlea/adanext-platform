# 0002: A user's settings never enter git

**Status:** Accepted

## Context

This repository is public and is consumed by many deployments. Each has its own domain, hosts and
choices, and none of them may end up in this repository, or need a fork of it.

## Decision

Manifests use `${PLATFORM_...}` placeholders only. A user keeps their settings in
`config/platform.local.toml`, which git ignores; `config/platform.example.toml` is the committed
template. `platformctl values` validates the settings against a strict schema (every key required,
unknown keys refused) and renders a ConfigMap that Flux substitutes from at apply time.
Secrets are never settings: they are Kubernetes Secrets the user creates (encrypted in their own
repository, or from a cloud secret store).

## Consequences

- One tagged release serves every deployment unchanged.
- A typo in a setting fails validation instead of deploying a wrong value.
- Changing a setting means re-applying the ConfigMap; Flux picks it up on its next run.
- A scrub check against a private word list runs before every push, as a second line of defence.
