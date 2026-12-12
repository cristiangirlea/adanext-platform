# 0020: The gateway and its backends use mutual TLS, with a TLS sidecar per backend and an internal CA

**Status:** Accepted.

## Context

The gateway checks every caller's token and then calls an MCP server inside the cluster. Until
now that call was plain HTTP on the cluster network. Network policies limit which pods can reach a
backend (decision 0018), but:

- nothing proves to a backend that a call comes from the gateway. A pod the policy admits by
  mistake, or a cluster whose network does not enforce policies, can call the backend directly
  and skip the token check;
- nothing protects the call on the wire between nodes.

The pinned gateway can originate TLS to a backend and present a client certificate: an MCP
target's `policies.tls.mtlsCertificateRef` names a Secret with `tls.crt`, `tls.key` and `ca.crt`.
It checks the backend's certificate against that `ca.crt`, for the target's host. The controller
passes a renewed Secret to the proxy without a restart. Most MCP servers serve plain HTTP and
cannot check a client certificate themselves.

The platform CA (the certificates module) is trusted by workstations and may sign only names
under the platform's domain. A backend is called by its cluster service name.

## Decision

- **An internal CA.** The certificates module adds a second CA, `platform-internal-ca`, and the
  ClusterIssuer `platform-internal`. Its name constraints (critical) allow only names under
  `svc.cluster.local` and no IP address. Workstations never trust it, and the platform CA's
  constraints do not include service names (settings refuse a platform domain that overlaps
  `svc.cluster.local`), so a certificate from either CA for the other's names is refused by
  every side that checks the constraints: the gateway and the sidecar both do. The constraints
  take effect at checking, not signing: cert-manager signs whatever name a request asks for.
  Like the platform CA, it keeps its key on renewal and its Secret is never pruned.
- **The gateway's client certificate.** The gateway module requests `agentgateway-backend-client`
  from `platform-internal`, for the proxy's service name, with the usage client authentication
  only.
- **A TLS sidecar per backend.** A backend module runs a TLS proxy in the server's pod. The proxy
  holds a certificate from `platform-internal` for the backend's service name, with the usage
  server authentication only. It accepts a connection only with a client certificate the internal
  CA signed for client use, directly and without an intermediate CA, and passes a call on only
  when that certificate names the gateway. The server listens on loopback, so the sidecar is its
  only way in. The sidecar's start script reloads nginx gracefully when the mounted certificate,
  key or CA changes, so renewals, the CA's included, take effect without a restart. It counts a
  set as loaded only once nginx runs new workers for it; a set nginx refuses is tried again at
  every check until it is accepted.
- **The gateway checks the backend.** The backend's target sets `mtlsCertificateRef` to the
  gateway's client certificate; the gateway checks the backend's certificate against the internal
  CA for the target's host, and nothing loosens that check.
- **The sidecar is nginx**, the image the logs module already runs, so the platform pins no
  further image. The test server is the first backend to use it. The server catalog will give
  each catalog server the same sidecar.

## Consequences

- A call that reaches a backend's port without the gateway's certificate is refused before the
  server sees it: 400 without a certificate or with one the internal CA did not sign for client
  use, 403 with one that names anything else.
- Anyone who can create or change a Certificate, or create a CertificateRequest, in any namespace
  can get a certificate from `platform-internal` for any service name, the gateway's included,
  and could then call a backend as the gateway. The same holds for the platform CA (certificates
  README). Grant those permissions to platform operators only. Reading the internal CA's Secret in
  `cert-manager`, or the gateway's Secret in `agentgateway-system`, gives the same power.
- A backend that serves TLS and checks client certificates itself could do without the sidecar;
  its module then sets the same target policy and checks the gateway's name itself.
- Each backend pod runs one more container (5m CPU and 16 MiB requested).
- The sidecar checks its files every 30 seconds, so a renewal takes effect up to 30 seconds after
  the kubelet updates the mounted Secret. A reload or stop closes calls still open after 10
  seconds, within the pod's 30-second grace period, so an event stream is cut once per renewal
  and its client reconnects. Replacing the CA key needs every backend's certificate
  and the gateway's reissued; calls fail until both sides hold the new ones.
- Who may request certificates decides who can pose as the gateway. Restricting the names each
  issuer signs at request approval is not part of this decision.
- Workload identity from the cluster (SPIFFE), which the gateway can also use, needs a SPIFFE
  provider in the cluster. The platform does not install one; it can replace the internal CA
  later without changing the sidecars' role.
