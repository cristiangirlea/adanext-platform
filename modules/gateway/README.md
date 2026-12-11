# gateway

The one MCP endpoint every client uses, `https://mcp.<domain>/mcp` (decision 0003). It refuses any
call that lacks a valid access token from the identity module, and it tells clients where to sign
in (RFC 9728 protected resource metadata).

## What it installs

- Certificate `mcp-tls` for `mcp.<domain>`, from the issuer `platform` (the certificates module),
  which cert-manager renews.
- Gateway `agentgateway-proxy` in `agentgateway-system` (class `agentgateway`), with one plain-HTTP
  listener; TLS ends in front of it. Its Service is ClusterIP: the ingress is the only way in.
- AgentgatewayPolicy `mcp-auth` on the whole Gateway, so every route is closed unless the call
  carries a token that:
  - is signed by the identity module's realm (keys fetched in the cluster through the `keycloak`
    Service, cached for 5 minutes);
  - has the issuer `https://auth.<domain>/realms/mcp` and the audience `https://mcp.<domain>/mcp`;
  - has not expired.
- The policy's resource metadata names the identity module as the authorization server, so MCP
  clients sign in there directly with the client `mcp-clients`.
- A ReferenceGrant in `keycloak` that lets the policy use the `keycloak` Service.
- NetworkPolicy `agentgateway-proxy`: any pod may reach the listener (port 80) and the readiness
  port; only the telemetry module's collector may read the metrics port, since its metrics are
  labelled by company. A new listener's port must be added there.
- AgentgatewayPolicy `access-log` on the whole Gateway: one console line per request in the OTel
  field set, each with the caller's `company` (`unknown` without a valid token). It removes the
  query string (`url.query`; a client may put a token or key there), the MCP resource URI (it may
  hold a query) and the error texts (they may quote a request or a backend's answer); the reason
  and the status stay. The gateway uses one access-log policy per request, and one on a listener
  comes before one on the Gateway: the telemetry module replaces this one on each listener with
  the same fields plus an export to its collector (decision 0012). No other module may set an
  access log.

Routes come from the modules that serve something (`mcp-test` now, the server catalog later).

## Values

`PLATFORM_DOMAIN`: the endpoint, the expected issuer and the expected audience.

## Secrets

None.

## Profiles

- `local`: an Ingress on k3d's bundled Traefik for `mcp.<domain>`, serving the certificate
  `mcp-tls`. Workstations trust it once they trust the local CA (the certificates module's
  README).
- `cloud`: not yet; it comes with the cloud layer.

## Tests

[tests/acceptance.py](tests/acceptance.py) checks a running platform with the `identity`, `gateway`
and `mcp-test` modules from the outside, like a client: what it must let through and what it must
refuse (no token, a token without the gateway's audience, a broken signature, `alg: none`, an expired
token), the discovery and sign-in metadata, PKCE and the redirect rules.

- Each refusal is made with a token that has exactly the fault it names (the audience is checked
  missing, the expired token is served before the wait), and is followed by a good call that must
  be served, so an outage cannot pass as a refusal.
- A call counts as served only with HTTP 200 and a JSON-RPC result; a tool call only when the tool
  reports no error.
- The registration probe uses a redirect URI no client may have, so even an open registration
  would leave no client behind. It needs Python 3.11+ and nothing else, changes
nothing, and takes about 90 seconds (it waits for a token to expire):

```sh
MCP_SMOKE_SECRET="$(kubectl -n keycloak get secret keycloak-admin \
  -o jsonpath='{.data.smoke-client-secret}' | base64 -d)" \
  python modules/gateway/tests/acceptance.py
```

The domain comes from `--domain`, `PLATFORM_DOMAIN` or `cluster.domain` in
`config/platform.local.toml`. `CA_FILE` adds a CA bundle when your local certificate authority is
not in Python's default store; `MCP_URL` and `AUTH_URL` override the derived addresses.
