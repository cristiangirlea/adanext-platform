"""platformctl: validate a user's settings and the modules, and render what Flux needs.

The package has one file per concern:

- `common`: the error type, TOML loading and the repository's paths;
- `contract`: the module contract (docs/modules.md) and its lint;
- `settings`: the settings schema and its validation;
- `values`: the values modules read, and the ConfigMap Flux substitutes from;
- `__main__`: the command line (`python -m platformctl`).

Standard library only (Python 3.11+), so the checks need no install step.
"""
