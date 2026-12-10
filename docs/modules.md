# The module contract

Everything the platform installs is a **module**: one folder under `modules/`, installed by Flux,
configured by values that never live in this repository. `python -m platformctl lint` checks the
layout, `module.toml` and the values (`make check` runs it); the rules under "Rules every module
follows" are checked by review (the `module-reviewer` agent and the pull request review).

## Layout

```
modules/<name>/
  module.toml              # what the module is, needs, provides and reads
  README.md                # what it does, its values, how to test it, what each profile changes,
                           # and whether it has a cloud profile yet
  base/                    # manifests shared by every profile (optional)
  profiles/
    local/kustomization.yaml   # required: k3d, free, nothing paid
    cloud/kustomization.yaml   # a managed cluster, once the module can be tested on one
  tests/                   # the module's acceptance checks (optional until the module has a live part)
```

`<name>` is lowercase letters, digits and dashes, and equals `name` in `module.toml`. Nothing
else sits in a module folder. A profile may still build from files elsewhere, so `make render`
also checks each profile's build: every `${...}` in it must be a value the module declares.

## module.toml

```toml
name = "gateway"
description = "One sentence: what the module gives the platform."
needs = ["identity"]            # other modules that must be enabled with it
provides = ["mcp-endpoint"]     # capabilities other modules and users rely on
values = ["PLATFORM_DOMAIN"]    # every ${PLATFORM_...} placeholder its manifests use
profiles = ["local", "cloud"]   # the profiles it has; local is required
```

Every key is required. `needs` must name existing modules with no cycle. Each profile listed has
`profiles/<profile>/kustomization.yaml`, and no other profile folder exists.

## Values: placeholders, never a user's settings

Manifests refer to settings as `${PLATFORM_...}` placeholders, for example
`host: auth.${PLATFORM_DOMAIN}`. A module lists every placeholder it uses in `values`, and uses
every value it lists. Each value comes from the configuration:

| Value | From the configuration |
|---|---|
| `PLATFORM_PROFILE` | `profile` |
| `PLATFORM_DOMAIN` | `cluster.domain` |
| `PLATFORM_MODULES` | `modules.enabled`, comma-separated |

A module that needs a new setting adds it to the configuration schema, to
`config/platform.example.toml` and to this table in the same change.

## How the values reach the cluster

1. A user copies `config/platform.example.toml` to `config/platform.local.toml`, which git ignores,
   and fills it in.
2. `make values` validates it and writes a ConfigMap, `platform-values` in `flux-system`, to
   `.data/platform-values.yaml` (git-ignored, since it holds the user's settings).
3. The user applies that ConfigMap once, and again after each change to their settings.
4. Flux's Kustomizations substitute the placeholders from it (`postBuild.substituteFrom`).

Flux replaces **every** `${...}` in what a module applies (everything under `base/` and
`profiles/`, generator inputs included), and an unknown one becomes empty. So the lint refuses any
`${...}` that is not a `${PLATFORM_...}` value. Text that must keep a literal `${...}` (a script, a
dashboard, an alert rule) writes it as `$${...}`, which Flux turns into `${...}`. Defaults such as
`${PLATFORM_X:=y}` are refused too: every value comes from the settings.

Secrets never go in the configuration. A module that needs one reads a Secret the user creates
(SOPS-encrypted in the user's own repository, or a cloud secret store), and its README says which.

## Rules every module follows

- **Pinned:** chart versions, image digests or tags, source commits. Never `latest` or a branch.
- **No user's settings in git:** hosts, domains, addresses and keys are placeholders. Examples use
  `example.invalid` and the RFC 5737 documentation addresses.
- **Least privilege:** no cluster-admin, no host paths, non-root containers unless the README says
  why.
- **Tested:** every listed profile renders (`make render`); a module with a live part has acceptance
  checks in `tests/` that its README shows how to run.
