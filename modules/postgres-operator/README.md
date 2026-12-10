# postgres-operator

The PostgreSQL operator, CloudNativePG (chart `0.30.0`, operator `1.31.0` pinned by digest), in
namespace `cnpg-system`. A module that needs a database declares a `Cluster` (`postgresql.cnpg.io/v1`)
in its own namespace; the operator creates the instances, keeps a replica in sync, fails over when the
primary is lost and generates the credentials Secret (`<cluster>-app`, keys `username`, `password`,
`uri`).

## What it installs

- HelmRepository `cloudnative-pg` and HelmRelease `cloudnative-pg` in `flux-system`, installing the
  operator and its resource definitions into `cnpg-system`. The operator runs as a non-root user with
  a read-only root filesystem and no capabilities (the chart's defaults), with a memory limit of 512Mi.
- Neither is pruned: uninstalling the chart would delete its resource definitions and with them every
  database. Remove them by hand, after every `Cluster` is gone, if you remove the platform.

The operator watches every namespace, since each module keeps its database next to it. It needs
a Kubernetes version that CloudNativePG 1.31 supports (its documentation lists them); on k3d,
choose the k3s image to match.

## Values

None.

## Secrets

None. Each `Cluster` gets its own generated Secret.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet. It comes with the cloud layer; a managed cluster may use a managed database instead.

## Tests

`make render` builds it. The identity module's database is the first `Cluster`; the gateway module's
acceptance check covers it end to end.
