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
  admin/                   # tools an administrator runs against a live module (optional)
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
| `PLATFORM_DOMAIN` | `cluster.domain` (not overlapping `svc.cluster.local`) |
| `PLATFORM_MODULES` | `modules.enabled`, comma-separated |
| `PLATFORM_SLO_AVAILABILITY` | `slo.availability`, such as `0.995` |
| `PLATFORM_SLO_LATENCY_SECONDS` | `slo.latency_seconds`, written as the metrics store writes a histogram bound (`1`, `2.5`) |
| `PLATFORM_SLO_LATENCY` | `slo.latency`, such as `0.95` |
| `PLATFORM_LIMITS_USER_REQUESTS` | `limits.user_requests_per_second`, such as `5` |
| `PLATFORM_LIMITS_USER_BURST` | `limits.user_burst`, such as `50` |
| `PLATFORM_LIMITS_COMPANY_REQUESTS` | `limits.company_requests_per_second`, such as `100` |
| `PLATFORM_LIMITS_COMPANY_BURST` | `limits.company_burst`, such as `500` |
| `PLATFORM_LIMITS_MESSAGE_BYTES` | `limits.message_bytes`, such as `2097152` |
| `PLATFORM_LIMITS_USER_PER_MINUTE` | `limits.user_requests_per_second` × 60 + `limits.user_burst`, such as `350` |
| `PLATFORM_LIMITS_COMPANY_PER_MINUTE` | `limits.company_requests_per_second` × 60 + `limits.company_burst`, such as `6500` |
| `PLATFORM_APPROVAL_MAX_AGE` | `approval.max_age`, seconds, such as `300` |

A module that needs a new setting adds it to the configuration schema, to
`config/platform.example.toml` and to this table in the same change.

## How the modules and values reach the cluster

The cluster needs Flux (its source and kustomize controllers, and the helm controller for modules
that install charts) and whatever each enabled module's README lists under its profile, such as the
Gateway API resource definitions for `gateway-controller`.

1. A user copies `config/platform.example.toml` to `config/platform.local.toml`, which git ignores,
   and fills it in: the profile, the domain, the source (`source.url` and `source.ref`: a tag in
   printable ASCII or a full commit hash, never a branch) and the enabled modules.
2. `make values` validates it and writes a ConfigMap, `platform-values` in `flux-system`, to
   `.data/platform-values.yaml`.
3. `make flux` validates it and writes the Flux objects that install the enabled modules to
   `.data/platform-flux.yaml`:
   - a `GitRepository`, `platform`, at `source.ref`;
   - one `Kustomization`, `platform-<module>`, per enabled module, applying
     `./modules/<module>/profiles/<profile>`. Its `dependsOn` lists the modules in its `needs`, and
     it has `wait: true`: it is ready only when everything it applied is ready, so a module starts
     after what it needs is running, not just submitted. cert-manager resources and Helm releases
     count as ready only once their controller reports `Ready` for their current spec, and a Helm
     release that is still reconciling or has stalled does not (`healthCheckExprs`, which needs
     Flux 2.5 or later); without that, Flux would call one ready before its status is written.
     A volume claim is ready once bound, except the identity module's `keycloak-backup`: only a
     scheduled job mounts it, so it may wait for that job's first run without holding back the
     modules after it.
     It prunes what it no longer applies,
     except the objects a module marks `kustomize.toolkit.fluxcd.io/prune: disabled`.
   - Every Kustomization substitutes the placeholders from `platform-values`
     (`postBuild.substituteFrom`).
4. The user applies both files to a cluster that runs Flux, the values first, and again after each
   change to their settings:

   ```sh
   kubectl apply -f .data/platform-values.yaml
   kubectl apply -f .data/platform-flux.yaml
   ```

   Both files are git-ignored, since they hold the user's settings. A settings file written before
   `[source]`, `[slo]`, `[limits]` or `[approval]` existed is refused until the table is added
   (copy it from the example). A module removed from `modules.enabled` leaves its Kustomization
   behind on the cluster until the user deletes it (`kubectl -n flux-system delete kustomization platform-<module>`), which removes what
   it applied.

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
- **Alerting rules:** a module that alerts on what it runs ships `base/rules.json` (JSON, which the
  metrics store reads as YAML) as a ConfigMap `rules-<module>` in namespace `metrics`, key
  `<module>.yml`, without a hash suffix, adds that name to the metrics module's projected `rules`
  volume, and tests each alert in `tests/rules-test.yml` (`make rules`). Rules name only series the
  store receives, and each has a `severity`, a summary and a description
  ([decision 0013](decisions/0013-alerting-rules-in-the-metrics-store.md)).
- **Dashboards:** a module that needs `dashboards` ships its dashboards as JSON files in a
  ConfigMap `dashboards-<module>` in namespace `dashboards`, which Grafana mounts as an optional
  volume in a folder of its own, `/etc/grafana/dashboards/<module>`. Queries name only series the metrics store receives,
  like alerting rules, and never write `${` (Flux would read it as a value)
  ([decision 0014](decisions/0014-dashboards-signed-in-through-the-identity-module.md)).
