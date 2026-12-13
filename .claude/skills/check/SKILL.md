---
name: check
description: Run everything CI runs for adanext-platform (make check) plus the scrub check that must pass before every push. Use before committing, before pushing, and when asked to "check" or "run the checks".
---

# Check

From the repository root, in bash (Git Bash on Windows):

1. `make check` runs, in order:
   - `lint`: every module, and every test fixture module, holds the contract in `docs/modules.md`, and the committed `config/platform.example.toml` is valid;
   - `test`: the unit tests (`tests/*_test.py`);
   - `render`: every profile of every module builds with `kubectl kustomize`;
   - `scripts`: every shell script parses;
   - `rules`: every module's alerting rules parse and pass their unit tests, with the metrics
     store's pinned promtool in Docker.
2. `make scrub WORDS=<word list>`: no listed word in a tracked or staged file, a file name, a
   commit message, an author or committer, or the content of a commit no remote has yet. The list is kept outside this repository; ask the maintainer for its path if you don't know it. Never copy the list into the repository or print its contents.
3. `git diff --check` and `git diff --cached --check`: no whitespace errors in the working copy
   or the index.

Report each step's result. A step that could not run is a failure, not a pass: say which one and why.
Before the final checks on a branch, merge `main` in, so the checks see what CI tests.
