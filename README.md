# adanext-platform

A configurable platform for MCP and agent traffic on Kubernetes: one gateway in front of every
server, sign-in through an identity provider, permissions per group and tool, and observability
across all of it. Every part is a module with a **local** profile (k3d on one machine, free) and, once
it can be tested on one, a **cloud** profile (a managed cluster), chosen by configuration.

The project is at its start: the repository has the module contract, the configuration and the
checks; the modules land one at a time.

## How it fits together

[docs/architecture.md](docs/architecture.md) describes the design: the request path, the layers,
many companies with their departments and teams, and scaling to thousands of users. The decisions
behind it are in [docs/decisions/](docs/decisions/).

- **Modules** live in `modules/<name>/`, each with a `module.toml` and one Kustomize folder per
  profile. [docs/modules.md](docs/modules.md) is the contract.
- **Your settings are never committed.** Copy `config/platform.example.toml` to
  `config/platform.local.toml` (git ignores it) and fill it in. Flux fills the manifests'
  `${PLATFORM_...}` placeholders from those settings.
- **Flux** installs the enabled modules from a pinned tag of this repository.

## Try it

```bash
cp config/platform.example.toml config/platform.local.toml   # then edit it
make values                                                  # validates, writes .data/platform-values.yaml (git-ignored)
make check                                                    # what CI runs
```

Requirements: Python 3.11+, kubectl, GNU make and bash.

## Contributing

Read [AGENTS.md](AGENTS.md): it holds the working rules for people and coding agents alike.

## Licence

[Apache-2.0](LICENSE)
