# identity

The OAuth 2.1 and OpenID Connect server every token comes from: Keycloak with the realm `mcp`, at
`https://auth.<domain>`. The gateway checks every call against this realm's signing keys.

## What it installs

- Namespace `keycloak`; Keycloak in development mode with its data on a 1Gi volume. Flux never
  prunes the namespace or the volume, so removing the module keeps the users added after the
  import and the `keycloak-admin` Secret. To remove them too, delete the namespace by hand
  (`kubectl delete namespace keycloak`) after the module is gone.
- The realm, imported once from [base/realm.json](base/realm.json); an existing realm is never
  overwritten, so later changes are made with `kcadm.sh` (below) or by a new realm import.
  - Client `mcp-clients`: public, PKCE (S256) required, redirects only to `localhost` and
    `127.0.0.1`. MCP clients sign in with it.
  - Clients `mcp-smoke` and `mcp-smoke-noaud`: client credentials, no user, for the gateway's
    acceptance check. `mcp-smoke`'s tokens live 10 seconds.
  - Scope `mcp` adds the gateway's audience (`https://mcp.<domain>/mcp`) to access tokens; access
    tokens live 5 minutes, offline sessions at most 30 days.
  - Anonymous client registration and self sign-up are off.
- A NetworkPolicy: only Traefik (`kube-system`) and the gateway controller, which fetches the
  signing keys (`agentgateway-system`), reach Keycloak's port.

## Administration

The public host serves only the realm `mcp` (`/realms/mcp/...` and its RFC 8414 metadata) and the
sign-in page's assets (`/resources/...`). The admin console and the `master` realm are not on it,
so the browser console cannot sign in. Administer the realm with Keycloak's `kcadm.sh` inside the
pod, which reaches Keycloak on its own loopback; it asks for the `keycloak-admin` Secret's password:

```sh
kubectl -n keycloak exec -it deploy/keycloak -- /opt/keycloak/bin/kcadm.sh config credentials \
  --server http://localhost:8080 --realm master --user admin --config /tmp/kcadm.config
kubectl -n keycloak exec -it deploy/keycloak -- /opt/keycloak/bin/kcadm.sh create users -r mcp \
  -s username=someone -s enabled=true --config /tmp/kcadm.config
```

Use the `username` from the Secret in place of `admin`. The session file lives in the pod's `/tmp`
and is gone when the pod restarts.

## Values

`PLATFORM_DOMAIN`: the issuer is `https://auth.${PLATFORM_DOMAIN}/realms/mcp`.

## Secrets (yours)

Secret `keycloak-admin` in namespace `keycloak`, created before the module, with three keys:
`username` and `password` (the first admin account) and `smoke-client-secret` (the secret of both
acceptance-check clients). Keep it SOPS-encrypted in your own repository, or create it by hand:

```sh
kubectl create namespace keycloak
kubectl -n keycloak create secret generic keycloak-admin \
  --from-literal=username=admin \
  --from-literal=password="$(openssl rand -base64 24)" \
  --from-literal=smoke-client-secret="$(openssl rand -hex 24)"
```

## Profiles

- `local`: an Ingress on k3d's bundled Traefik for `auth.<domain>` (the realm and its assets
  only); Traefik's default certificate must cover it (a local wildcard certificate for
  `*.<domain>`).
- `cloud`: not yet. Production identity (a database, replicas, federation with each company's
  identity provider, decision 0007) comes with the identity layer.

## Tests

The gateway module's acceptance check ([../gateway/tests/acceptance.py](../gateway/tests/acceptance.py))
covers this module's side of sign-in: the issuer, PKCE, the redirect rules and closed registration.
