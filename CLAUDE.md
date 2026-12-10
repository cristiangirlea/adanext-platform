@AGENTS.md

Claude-specific: path-scoped rules are in `.claude/rules/`; `/check` runs what CI runs plus the
scrub check; `/new-module` scaffolds a module that holds the contract; the `module-reviewer` agent
reviews a module change before its pull request. A post-edit hook runs `python -m platformctl lint`.
Your own notes go in `CLAUDE.local.md` (ignored).
Multi-step work: the user-level `/autonomous-delivery` skill and its `delivery-reviewer` agent
follow this file's rules.
