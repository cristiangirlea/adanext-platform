# certificates

The issuers every module requests its TLS certificates from: the ClusterIssuer `platform` for
names under the platform's domain, and `platform-internal` for cluster service names (calls
between the gateway and its backends, decision 0020). A module asks for an issuer by name and
never needs to know what stands behind it, so the same `Certificate` works on every profile. It
needs the [cert-manager](../cert-manager/) module.

## What it installs

On `local`, a CA of the cluster's own:

- Issuer `platform-root` in `cert-manager` (self-signed), which signs only the CA below; no other
  namespace can use it.
- Certificate `platform-ca` in `cert-manager`: an ECDSA P-256 CA, valid for 10 years, with its
  private key in the Secret `platform-ca`. Renewal keeps the key. Its X.509 name constraints
  (critical) allow `<domain>` and the names under it, and no IP address. Neither the Certificate
  nor its Secret is pruned: a new CA would have to be trusted again everywhere.
- ClusterIssuer `platform`, which signs each module's certificates with that CA. cert-manager
  renews them before they expire, and the ingress controller serves the new ones.
- Certificate `platform-internal-ca` in `cert-manager`, also signed by `platform-root`: a second
  ECDSA P-256 CA, valid for 10 years, whose name constraints (critical) allow only names under
  `svc.cluster.local` and no IP address. Renewal keeps its key, and neither it nor its Secret is
  pruned. ClusterIssuer `platform-internal` signs with it. Workstations never trust it: it is for
  the gateway's client certificate and its backends' server certificates, which check each other
  against it. Both sides check its name constraints (the pinned gateway refuses a backend
  certificate outside them), so a certificate it signs for another name is refused.

## The internal CA

Name constraints take effect when a certificate is checked, not when it is signed: cert-manager's
CA issuers sign whatever name a request asks for. The same rules as below hold for
`platform-internal`: anyone who can create or change a
Certificate, or create a CertificateRequest, in any namespace can get a certificate from it for any
cluster service name, the gateway's included, and call a backend as the gateway; anyone who can
read Secrets in `cert-manager` can read its key. Grant both to platform operators only. Its
certificates are never served to a workstation, and a service-name certificate from the platform
CA is refused by its constraints (settings keep the platform's domain apart from
`svc.cluster.local`), so neither CA's certificates pass for the other's names where constraints
are checked.

If its key is replaced (its Secret deleted or restored from elsewhere), renew every Certificate
from `platform-internal`, as below for `platform`. Calls between the gateway and a backend fail
until both sides hold certificates from the new key; a backend's TLS sidecar reloads them on its
own within 30 seconds of the change.

## What trusting the CA means

A workstation that trusts this CA accepts any certificate it signs, so treat it like a key to the
platform's names:

- **Who can get a certificate.** cert-manager approves every request by default. Anyone who can
  create, update or patch a Certificate, or create a CertificateRequest, in any namespace can
  obtain one from `platform` for any name the CA allows, `auth.<domain>` and `mcp.<domain>`
  included (changing a Certificate's names or issuer reissues it). They can also ask for
  `isCA: true` and keep an intermediate CA whose key never enters the cluster: workstations that
  trust `platform-ca` then trust what it signs, until it expires, even after their permissions are
  taken away; only replacing the CA key (below) ends that. Grant those permissions to platform
  operators only. Annotating an Ingress or a Gateway does not request a certificate: the
  cert-manager module switches those controllers off.
- **Who can reach the key.** Anyone who can read Secrets in `cert-manager`, or create pods (or
  anything that makes pods) there, can read the CA's private key. Keep both to platform
  operators.
- **What the name constraints do.** They are a second line, not the first: clients that check
  them on a trusted root (OpenSSL-based ones, such as Python's, do; the unit tests show it)
  refuse a certificate for another name or an IP address. Not every client checks them on a
  root, so a stolen CA key could still be used against those that do not.
- **Prefer trust for one program over trust for the whole system** where the program allows it
  (below): it limits what the CA can reach to the tools that need the platform.

## Trusting the CA on a workstation

An administrator exports the CA certificate. Reading it needs read access to the Secret, which
also holds the private key; the command keeps only the public `ca.crt`:

```bash
kubectl -n cert-manager get secret platform-ca -o jsonpath='{.data.ca\.crt}' | base64 -d > platform-ca.crt
```

Share `platform-ca.crt` (it is public). Then, for one program at a time:

- Node.js: `NODE_EXTRA_CA_CERTS=/path/to/platform-ca.crt` (added to Node's own list).
- Python with Requests: `REQUESTS_CA_BUNDLE` set to a bundle that holds your usual CAs and this
  one (Requests uses its own bundle, not the system's).
- Python's standard library: `SSL_CERT_FILE` set to such a bundle.
- Firefox: import it in a dedicated profile, under Settings, Certificates.

Or for the whole system:

- Windows (current user): `Import-Certificate -FilePath platform-ca.crt -CertStoreLocation Cert:\CurrentUser\Root`
- macOS: `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain platform-ca.crt`
- Debian or Ubuntu: copy it to `/usr/local/share/ca-certificates/platform-ca.crt` and run
  `sudo update-ca-certificates`.

Check what the hosts serve against it with the acceptance check below.

## When the CA changes

- **The cluster is recreated:** a new CA with a new key is made, and every certificate comes from
  it. Export it and trust it again, then remove the old one.
- **The platform's domain changes:** the module certificates follow the new names on their own, but
  cert-manager does not reissue the CA for a change of its name constraints alone. Renew it, with
  the same key, then export and trust it again:
  `cmctl renew -n cert-manager platform-ca` (cert-manager's command-line tool). Until then, clients
  that check the constraints refuse the new names.
- **The CA key is replaced** (its Secret deleted or restored from elsewhere): the module
  certificates are not reissued on their own and stay signed by the old key. First check the new
  CA is ready (`kubectl -n cert-manager get certificate platform-ca` shows `True`), then renew the
  certificates `platform` issued, and only those:

  ```bash
  (
    set -euo pipefail
    list=$(kubectl get certificates.cert-manager.io -A -o jsonpath='{range .items[*]}{.spec.issuerRef.kind} {.spec.issuerRef.name} {.metadata.namespace} {.metadata.name} {.spec.issuerRef.group}{"\n"}{end}')
    while read -r kind issuer ns name group; do
      [ "$kind $issuer ${group:-cert-manager.io}" = "ClusterIssuer platform cert-manager.io" ] || continue
      cmctl renew -n "$ns" "$name"   # stops at the first failure
    done <<< "$list"
  )
  ```

  Then trust the new CA and run the acceptance check with it before removing the old CA.

## Upgrading from a hand-made certificate

Earlier versions served `auth.<domain>` and `mcp.<domain>` with the ingress controller's default
certificate, made by hand. The identity and gateway modules now need this module.

1. Add `cert-manager` and `certificates` to `modules.enabled` in your settings, point `source.ref`
   at the new version, and run `make values` and `make flux` (both refuse settings that enable a
   module without the modules it needs).
2. Apply the two files. Flux installs cert-manager, then the CA, then the modules that serve hosts.
   From the moment a module's Ingress switches to its new certificate, clients that do not trust
   the new CA yet are refused: plan a short window, and tell users.
3. Export the new CA and trust it (above). Run the acceptance check with it: every host must pass.
4. Only then remove the old default certificate from the ingress controller, and its CA from the
   trust stores, if nothing else needs them.

## Values

| Placeholder | Used for |
|---|---|
| `PLATFORM_DOMAIN` | The domain the local CA may sign for. |

## Secrets

None to create. `platform-ca` and `platform-internal-ca` hold the CAs' private keys: never copy
them out of the cluster.

## Profiles

- `local`: the CAs above.
- `cloud`: not yet. It comes with the cloud layer, where `platform` becomes an ACME issuer.

## Tests

[tests/acceptance.py](tests/acceptance.py) checks a running cluster, read-only, and reads no
Secret:

- the issuers `platform` and `platform-internal` are ready;
- every Certificate from either is ready and valid for at least a week;
- every host those Certificates name, and every `--expect` host, is served by an Ingress TLS
  entry whose Secret comes from a Certificate from `platform` that covers it (an entry without
  one would get the ingress controller's default certificate);
- each of those hosts serves a certificate that the given CA file alone verifies, for that host.

```bash
python modules/certificates/tests/acceptance.py --ca-file platform-ca.crt \
  --expect auth.<domain> --expect mcp.<domain> [--context NAME] [--address 127.0.0.1]
```

Every host a `platform` Certificate names is checked; `--expect` adds the hosts that must be there
even if their Certificate is missing (one per module that serves a host). Ingresses for other
hosts are left alone. `--address` connects to that IP for every host, for a workstation whose DNS
does not resolve the platform's names. Its logic is unit-tested in `tests/certificates_acceptance_test.py`, including a
real TLS server showing that a name outside the domain, or an IP address, is refused.

The install objects (`make flux`) hold each module back until its cert-manager resources and Helm
releases report `Ready` for their current spec, so the modules that request certificates start
after the issuer works. That needs Flux 2.5 or later.
