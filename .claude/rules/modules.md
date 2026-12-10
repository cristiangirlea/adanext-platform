---
paths:
  - "modules/**"
  - "tests/fixtures/modules/**"
---

# Working in a module

- The contract is `docs/modules.md`: `module.toml` with every key, `README.md`, a `local` profile,
  and one `profiles/<profile>/kustomization.yaml` per listed profile. The post-edit hook runs the
  lint; fix what it reports before moving on.
- Settings are `${PLATFORM_...}` placeholders, each listed in `values` and each listed one used.
  A new setting goes into `platformctl/settings.py` (the schema), `platformctl/values.py` (`VALUES`),
  `config/platform.example.toml`, the table in `docs/modules.md` and a unit test, in the same change.
- Pin everything that runs: a chart `version`, an image by tag and digest, a source by tag or
  commit. Never `latest`, a branch or a floating range.
- Put what both profiles share in `base/`; a profile holds only what differs. `local` is free and
  runs on k3d; `cloud` must not depend on anything only k3d has.
- No user's settings: hosts are `<service>.${PLATFORM_DOMAIN}`, examples use `example.invalid`
  and RFC 5737 addresses. Secrets are Secrets the user creates; the README names them.
- Least privilege: namespaced roles, non-root containers with a read-only root filesystem where the
  image allows, resource requests and limits, no host paths or host network unless the README says
  why.
- A module with a live part gets acceptance checks in `tests/` and a README section showing how to
  run them against a cluster.
