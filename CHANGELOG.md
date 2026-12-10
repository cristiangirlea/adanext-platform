# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Local settings in `config/platform.local.toml`, which git ignores. `python -m platformctl values`
  (or `make values`) validates them against the modules present and renders the `platform-values`
  ConfigMap that Flux substitutes into the manifests.
- The module contract: each module has a `module.toml`, a README and a `local` and `cloud`
  profile. `python -m platformctl lint` checks it, and `make render` builds every profile and
  refuses any substitution that is not a declared platform value.
- `make check`, which runs the lint, the unit tests, the renders and the shell syntax checks, and
  `make scrub`, which keeps the words on a private list out of everything a push publishes.
- The architecture and decision records for a platform serving many companies (company,
  departments, teams, users) and thousands of users.

[Unreleased]: https://github.com/cristiangirlea/adanext-platform/commits/main
