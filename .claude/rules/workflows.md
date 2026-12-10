---
paths:
  - ".github/**"
---

# CI workflows

- Jobs run on `ubuntu-latest` (or `windows-latest`) only. This repository is public: never a
  self-hosted runner, never a runner variable.
- Every action is pinned to a full commit SHA with its version in a comment
  (`actions/checkout@<sha> # v4.4.0`).
- `permissions: contents: read` at the top; a job that needs more says why in a comment.
- No secrets in pull request jobs; `pull_request_target` is not used.
- CI runs `make check` and nothing that `make check` does not run locally, so a local pass predicts
  a CI pass. Documentation-only changes skip CI with `paths-ignore: ['*.md', 'docs/**.md']`; a
  Markdown file a test reads must not match those patterns.
- Set `timeout-minutes` on every job.
