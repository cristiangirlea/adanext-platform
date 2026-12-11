# adanext-platform

A public framework: an MCP and agent platform on Kubernetes for many companies and thousands of
users, built from modules that each have a `local` profile and, once it can be tested on a
managed cluster, a `cloud` one. Read [docs/architecture.md](docs/architecture.md) first; the module
contract is [docs/modules.md](docs/modules.md).

## Layout

| Path | Holds |
|---|---|
| `modules/<name>/` | One module: `module.toml`, `README.md`, `base/`, `profiles/local/` (and `cloud/` once tested), `tests/`, `admin/` (tools an administrator runs). |
| `config/platform.example.toml` | The committed settings template. A user's `config/platform.local.toml` is git-ignored. |
| `platformctl/` | `python -m platformctl`: validates settings and modules, renders the values ConfigMap and the Flux objects that install the modules. |
| `scripts/scrub-check.sh` | Fails on any word from a private list (run before every push). |
| `tests/` | Unit tests (`*_test.py`) and fixture modules. |
| `docs/` | [architecture.md](docs/architecture.md), the module contract, and [decisions/](docs/decisions/) (one record per decision; a new record supersedes, never an edit). |

## Checks

`make check` runs everything CI runs (`.github/workflows/ci.yml`): `lint`, `test`, `render`,
`scripts`, `rules`. It needs Python 3.11+, kubectl, bash and Docker (for promtool), and no
cluster. Before every push, also run `make scrub WORDS=<private word list>`; the list is kept
outside this repository, so CI cannot run it. `/check` runs both.

## What changes a cluster (the maintainer's step, never an agent's)

`kubectl apply|delete|patch|edit`, `helm install|upgrade|uninstall`, `flux bootstrap|reconcile`,
`tofu apply`, and anything that creates cloud resources or costs money. Write the change and hand
over the exact command.

## Working rules

- **One purpose per branch** (`area/short-name`), one issue, one pull request that says
  `Fixes #N`. Larger work is a feature branch with branches merged into it. A branch finishes
  everything its issue asks.
- **Tested before merged:** `make check` and the scrub check on the merge with `main`, new tests
  for every behaviour added or changed, CI green, an independent review and a security read of
  the diff. Every defect, security point or missing test the review finds in the code the branch
  touches is fixed before the push; nits are dropped (at most a line in the pull request); only
  work outside the branch becomes an issue. Merge `main` in once before the final checks.
- **Merges** go through the pull request on the head all of that ran on:
  `gh pr merge <n> --merge --delete-branch --match-head-commit <sha>`. Never `--auto` or
  `--admin`, never push to `main`, never force-push, never tag.
- **Commits:** reviews are text, commits are changes. Findings and their reasons go in the review
  on the pull request, not a commit per finding; unrelated changes get their own commits. Plain
  sentences, area first (`Gateway: ...`, `Config: ...`), no conventional-commit prefixes, no AI
  attribution lines.
- **No user's settings in git:** domains, hosts, addresses, names, keys and paths are
  placeholders (`example.invalid`, RFC 5737 addresses) or come from `config/platform.local.toml`.
  Secrets never go in the configuration.
- **Pinned:** chart versions, image digests or tags, action SHAs. Never `latest` or a branch.
- **CI runs on GitHub's hosted runners only**: a public repository's pull requests must never
  reach a self-hosted runner.
- **Public text:** issues, pull requests, commits and docs describe this project only, in neutral
  words; they never compare it with other products.
- **Changelog and releases.** [CHANGELOG.md](CHANGELOG.md) follows Keep a Changelog. A change
  users get has its line under `## [Unreleased]`, added in one Markdown-only changelog pull
  request after the code pull requests merge (code branches leave the file alone; CI-, test- and
  internal-docs-only changes skip it). A release, only when the maintainer asks, is a prep pull
  request that moves those lines under `## [X.Y.Z] - YYYY-MM-DD`, updates the compare links and
  every place naming the version, and says "Part of #N"; after it merges, the maintainer tags
  `vX.Y.Z` on that merge commit and the release notes are that section.
