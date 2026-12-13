# mcp-test

A small MCP server behind the gateway, so the gateway's acceptance check has something to list and
call: the MCP reference "everything" server (`@modelcontextprotocol/server-everything` 2.4.1) over
Streamable HTTP, served at `https://mcp.<domain>/mcp`.

## What it installs

- Namespace `mcp-test` and a Deployment of the server. Its whole npm dependency tree is pinned by
  [base/packages/package-lock.json](base/packages/package-lock.json), with integrity hashes; an init
  container installs exactly that with `npm ci --ignore-scripts`. Both containers run as a non-root
  user with no added capabilities and no service account token.
- The server's one outbound fetch (the `gzip-file-as-resource` tool) is limited to
  `example.invalid`, which never resolves.
- Mutual TLS between the gateway and the server (decision 0020). The server listens on loopback
  only; a TLS sidecar (nginx, the image the logs module runs) serves port 3443 with the Certificate
  `mcp-everything-tls` from the issuer `platform-internal`, for
  `mcp-everything.mcp-test.svc.cluster.local`. It accepts a call only with a client certificate
  the internal CA signed for client use that names the gateway, and passes it to the server
  unbuffered, so event streams flow as they come. Without such a certificate the answer is 400; with
  one naming anything else, 403. No intermediate CA is accepted. Its start script,
  [base/tls-run.sh](base/tls-run.sh), reloads nginx within 30 seconds of a change to the mounted
  certificate, key or CA, so renewals take effect without a restart, and stops it gracefully on the
  pod's stop signal. A stop or reload lets open calls finish for at most 10 seconds, then closes
  them; a client reconnects its event stream. Its configuration is [base/tls.conf](base/tls.conf).
- A NetworkPolicy: only the gateway's proxy pods (label
  `gateway.networking.k8s.io/gateway-name: agentgateway-proxy` in `agentgateway-system`) reach the
  sidecar's port, so no other pod, even in the gateway's namespace, can skip the token check.
- NetworkPolicy `mcp-everything-egress`: the server's pod reaches only the cluster's DNS and, for
  the npm registry its install step reads, TCP 443 on addresses outside the private, shared, loopback and link-local ranges; any other
  connection it opens is refused (decision 0019). The policy covers the whole pod, so the
  server's process could reach the registry too. A registry mirror on a private network needs an
  egress rule for its range added in your profile; one inside the cluster, a rule naming its
  namespace and pods.
- AgentgatewayBackend `mcp-test` and HTTPRoute `mcp` in `agentgateway-system`, which route `/mcp`
  and `/.well-known/oauth-protected-resource` to it through the gateway's policy. The target
  presents the gateway's client certificate (`agentgateway-backend-client`, the gateway module) and
  checks the server's against the internal CA.

- AgentgatewayPolicy `mcp-test-approval` ([base/approval.yaml](base/approval.yaml)), which marks
  the tool `get-env` for approval (decisions 0021 and 0022): a call to it is passed on only with a token
  whose `auth_time` is at most `approval.max_age` seconds old. A token without `auth_time` (a
  service account) is refused it; the refusal is a tool error that asks for a fresh sign-in
  (OpenID Connect `prompt=login`). The tool stays listed, and other tools are unchanged. A module
  of your own marks its tools the same way, on its own backend.

It needs the [certificates](../certificates/) module for the issuer `platform-internal`.

It is for testing the platform; leave it out of a platform that serves real users.

## Upgrading to mutual TLS

On an installed platform, the gateway calls the server over TLS on port 3443 as soon as the new
target applies, but the old pod serves plain HTTP until it is gone, and the new one serves only
once its install step has run. Calls to `/mcp` fail until the rollout has finished
(`kubectl -n mcp-test rollout status deployment/mcp-everything`) and the gateway has the new
target; then run the gateway module's acceptance check.

## Values

`PLATFORM_APPROVAL_MAX_AGE` (`approval.max_age`): how recent a sign-in a marked tool needs.

## Secrets

None.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

Covered by the gateway module's acceptance check, whose calls now reach the server over mutual
TLS, and by the certificates module's, which checks that its Certificate is ready. Without a
cluster, `tests/backend_mtls_test.py` checks the rendered objects, runs the handshakes between
certificates made as they describe, and runs the start script with a stand-in nginx (on Linux).
