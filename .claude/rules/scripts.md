---
paths:
  - "platformctl/**"
  - "scripts/**"
  - "tests/**/*.py"
  - ".claude/hooks/**"
---

# Scripts and tests

- Python is the standard library only (3.11+: `tomllib`), so `make check` needs no install step.
  Never name a module or script after a standard-library module (`platform.py` would shadow `platform`).
- `platformctl/` keeps one file per concern (`common`, `contract`, `settings`, `values`, `__main__`);
  a new concern gets its own file, not a longer one.
- Every behaviour of `platformctl/` has a unit test in `tests/*_test.py`, including the error
  path and its message. A check that cannot run fails; it never passes quietly.
- Errors say what to fix in one line (`config: cluster.domain must be ...`), on stderr, with exit
  code 1; nothing is written to stdout when the input is invalid.
- Shell scripts start with `set -uo pipefail` (or `-euo`), quote every expansion, and parse with
  `bash -n` (`make scripts`). They run the same in Git Bash on Windows and bash on Linux: LF
  endings (`.gitattributes`), no GNU-only flags without a fallback.
- Paths come from arguments, the repository root or environment variables; never a machine path.
