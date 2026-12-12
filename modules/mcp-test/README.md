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
- A NetworkPolicy: only the gateway's proxy pods (label
  `gateway.networking.k8s.io/gateway-name: agentgateway-proxy` in `agentgateway-system`) reach the
  server, so no other pod, even in the gateway's namespace, can skip the token check.
- NetworkPolicy `mcp-everything-egress`: the server's pod reaches only the cluster's DNS and, for
  the npm registry its install step reads, TCP 443 on addresses outside the private, shared, loopback and link-local ranges; any other
  connection it opens is refused (decision 0019). The policy covers the whole pod, so the
  server's process could reach the registry too. A registry mirror on a private network needs an
  egress rule for its range added in your profile; one inside the cluster, a rule naming its
  namespace and pods.
- AgentgatewayBackend `mcp-test` and HTTPRoute `mcp` in `agentgateway-system`, which route `/mcp`
  and `/.well-known/oauth-protected-resource` to it through the gateway's policy.

It is for testing the platform; leave it out of a platform that serves real users.

## Values

None.

## Secrets

None.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

Covered by the gateway module's acceptance check.
