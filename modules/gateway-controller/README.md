# gateway-controller

The agentgateway controller (chart `v1.8.1`, images pinned by digest) and its four custom resource
definitions (`agentgateway.dev`), installed by Flux from `oci://cr.agentgateway.dev/charts` into
namespace `agentgateway-system`. It is a module of its own because the gateway module's resources
need these CRDs to exist before Flux can apply them.

## What it installs

- HelmRepository `agentgateway` and two HelmReleases in `flux-system`: `agentgateway-crds`, then
  `agentgateway` (the controller, which creates a proxy Deployment for each Gateway).
- The controller writes namespaced resources in `agentgateway-system` only (the chart's
  `rbac.gatewayNamespaces`; its default is every namespace), so Gateways elsewhere are not served.
  It has a memory limit of 512Mi.
- The CRD release and the repository are never pruned: uninstalling the CRDs would delete every
  gateway policy and backend with them. Remove them by hand if you remove the platform.

It does not install the Kubernetes Gateway API CRDs (`gateway.networking.k8s.io`) the controller
builds on. On the `local` profile, k3d's bundled Traefik already installs them; installing them a
second time would give them two owners that undo each other's changes.

## Values

None.

## Secrets

None.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet. It comes with the cloud layer, with the Gateway API CRDs from whichever source
  the managed cluster provides.

## Tests

`make render` builds it. Whether the controller runs is covered by the gateway module's acceptance
check.
