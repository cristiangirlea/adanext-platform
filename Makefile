# The checks CI runs. They need Python 3.11+, kubectl (for kustomize), bash and, for the alerting
# rules, Docker (to run the metrics store's own promtool); no cluster.
SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
# python3 where it exists (Linux, macOS); python on Windows, where python3 may be a store stub.
PY ?= $(shell command -v python3 >/dev/null 2>&1 && python3 -c 'import sys' 2>/dev/null && echo python3 || echo python)

.PHONY: check lint test render scripts rules values flux scrub

## check: everything CI runs, in order.
check: lint test render scripts rules

## lint: every module holds the contract (docs/modules.md) and the committed example settings are valid.
lint:
	@$(PY) -m platformctl lint
	@$(PY) -m platformctl lint --modules tests/fixtures/modules
	@$(PY) -m platformctl check-settings config/platform.example.toml

## test: the unit tests.
test:
	@$(PY) -m unittest discover -s tests -p '*_test.py'

## render: every profile of every module (and of the test fixtures) builds with kustomize. The
## fixtures must render at least one profile, so a lost fixture fails instead of passing on nothing.
render:
	@shopt -s nullglob; n=0; f=0; for d in modules/*/profiles/* tests/fixtures/modules/*/profiles/*; do \
	  kubectl kustomize "$$d" | $(PY) -m platformctl check-rendered "$${d%/profiles/*}" \
	    || { echo "render failed: $$d"; exit 1; }; n=$$((n+1)); \
	  case "$$d" in tests/*) f=$$((f+1)) ;; esac; done; \
	  test "$$f" -gt 0 || { echo "render: no fixture profile found under tests/fixtures/modules"; exit 1; }; \
	  echo "render: $$n profiles build"

## scripts: shell scripts parse.
scripts:
	@for f in scripts/*.sh .claude/hooks/*.sh modules/*/base/*.sh modules/*/admin/*.sh; do bash -n "$$f"; done

## rules: every module's alerting rules parse and pass their unit tests, with the pinned promtool.
rules:
	@bash scripts/rules-check.sh

## values: validate config/platform.local.toml and write the ConfigMap Flux substitutes from to
## .data/platform-values.yaml (git-ignored: it holds your settings).
values:
	@$(PY) -m platformctl values --out .data/platform-values.yaml

## flux: validate config/platform.local.toml and write the Flux objects that install the enabled
## modules to .data/platform-flux.yaml (git-ignored: it holds your source and module choice).
flux:
	@$(PY) -m platformctl flux --out .data/platform-flux.yaml

## scrub: no word from a private list in any tracked file or commit message. Run before every push:
## make scrub WORDS=<file with one word per line, kept outside this repository>
scrub:
	@test -n "$(WORDS)" || { echo "usage: make scrub WORDS=<file with one word per line>"; exit 1; }
	@bash scripts/scrub-check.sh "$(WORDS)"
