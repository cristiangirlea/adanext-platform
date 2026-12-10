# cert-manager

cert-manager (chart `v1.21.3`, every image pinned by digest) in namespace `cert-manager`. It issues
and renews the platform's TLS certificates. The [certificates](../certificates/) module adds the
issuer `platform`; a module that serves a host requests a `Certificate` for it from that issuer, in
its own namespace, and its Ingress serves the Secret cert-manager writes.

## What it installs

- HelmRepository `jetstack` and HelmRelease `cert-manager` in `flux-system`, installing the
  controller, its webhook and CA injector, and the resource definitions into `cert-manager`.
  - The pods run as non-root users with a read-only root filesystem and no capabilities (the
    chart's defaults), each with requests and a memory limit.
  - Leader election uses a lease in `cert-manager`, so it needs no role in `kube-system`.
  - Its Ingress and Gateway controllers are off: a certificate comes only from a `Certificate` or
    `CertificateRequest` someone creates, never from an annotation anyone who can edit an Ingress
    or a Gateway could add.
- Neither is pruned, and Helm keeps the resource definitions: removing them would delete every
  Certificate and issuer, the local CA's included. Remove them by hand, after everything that uses
  them is gone, if you remove the platform.

## Values

None.

## Secrets

None. Each Certificate's Secret is written by cert-manager.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`make render` builds it. The certificates module's acceptance check covers it end to end.
