---
name: new-module
description: Scaffold a new adanext-platform module that holds the contract (module.toml, README, base, a local profile and a cloud one once it can be tested, tests) and wire in any new setting it needs. Use when asked to add, create or start a module.
---

# New module

Read `docs/modules.md` first; it is the contract this scaffold must meet.

1. **Name and scope.** The name is lowercase letters, digits and dashes, and says what the module
   gives the platform (`gateway`, `identity`, `observability`). One module, one capability. Write the
   one-sentence `description` before any manifest.
2. **Create the folder** `modules/<name>/`:
   - `module.toml` with every key: `name`, `description`, `needs`, `provides`, `values`, `profiles`.
   - `README.md`: what it does, what it needs and provides, its values, the Secrets the user creates,
     what each profile changes, and how to run its acceptance checks.
   - `base/kustomization.yaml` and the shared manifests.
   - `profiles/local/kustomization.yaml` (required) and `profiles/cloud/kustomization.yaml` once the
     module can be tested on a managed cluster; each references `../../base` and holds only what
     differs. The README says whether the cloud profile exists yet.
   - `tests/` for acceptance checks once the module has a live part, and `admin/` for tools an
     administrator runs against it (both are never applied or substituted).
3. **Settings.** Use only `${PLATFORM_...}` placeholders. For a setting the configuration does not
   have yet, add it in the same change to `platformctl/settings.py` (the schema), `platformctl/values.py`
   (`VALUES`), `config/platform.example.toml`, the table in `docs/modules.md`, and a unit test.
4. **Pin** every chart version, image (tag and digest) and source (tag or commit).
5. **Check:** `make lint` and `make render`, then `/check`. Every listed profile must render.
6. **Review:** run the `module-reviewer` agent on the diff before the pull request.
