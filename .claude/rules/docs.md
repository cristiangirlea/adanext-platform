---
paths:
  - "**/*.md"
---

# Writing in this repository

- Plain sentences; say what a thing does and why, for someone who has not seen the conversation
  that led to it.
- Describe this project only. Never compare it with other products, and name no person,
  machine, domain or private repository. Examples use `example.invalid`.
- Docs follow the code in the same pull request: a new setting, value or command is documented
  where users look for it (`docs/modules.md`, the module's README, `config/platform.example.toml`).
- `CHANGELOG.md` is changed only in a changelog pull request (AGENTS.md, "Changelog and
  releases"), never in a code branch.
- AGENTS.md stays under about 100 lines and points to docs instead of copying them.
