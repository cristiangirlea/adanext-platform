# identity

The OAuth 2.1 and OpenID Connect server every token comes from: Keycloak with the realm `mcp`, at
`https://auth.<domain>`. The gateway checks every call against this realm's signing keys.

## What it installs

- Namespace `keycloak`; Keycloak in production mode, two replicas that share sessions and caches
  and find each other through the database. A rolling update starts a new replica before it stops
  an old one; a disruption budget keeps one replica serving through voluntary evictions such as a
  node drain, as long as another node can take the evicted pod (on a one-node cluster a drain
  waits instead). Each replica opens at most 20 database connections, and is ready only while its
  database pool works.
- Its database: a PostgreSQL `Cluster` `keycloak-db` of two instances (a primary and a replica the
  operator promotes if the primary is lost), from the `postgres-operator` module. The operator
  generates the credentials Secret `keycloak-db-app`; Keycloak reads it and connects to
  `keycloak-db-rw`, which always points at the primary.
- Flux never prunes the namespace, the database or the database's NetworkPolicy, so removing the
  module keeps the users and the `keycloak-admin` Secret, still closed to other pods. To remove
  them too, delete the namespace by hand (`kubectl delete namespace keycloak`) after the module is
  gone.
- The realm, imported once from [base/realm.json](base/realm.json); an existing realm is never
  overwritten, so later changes are made with `kcadm.sh` (below) or by a new realm import.
  - Client `mcp-clients`: public, PKCE (S256) required, redirects only to `localhost` and
    `127.0.0.1`. MCP clients sign in with it.
  - Clients `mcp-smoke` and `mcp-smoke-noaud`: client credentials, no user, for the gateway's
    acceptance check. `mcp-smoke`'s tokens live 10 seconds.
  - Scope `mcp` adds the gateway's audience (`https://mcp.<domain>/mcp`) to access tokens; access
    tokens live 5 minutes, offline sessions at most 30 days.
  - Anonymous client registration and self sign-up are off.
- NetworkPolicies: only Traefik (`kube-system`) and the gateway controller, which fetches the
  signing keys (`agentgateway-system`), reach Keycloak's HTTP port; only the other Keycloak pods
  reach its cache ports (7800, 57800); only Keycloak, the other database instance and the operator
  (`cnpg-system`) reach PostgreSQL.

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
and is gone when the pod restarts; with two replicas, `deploy/keycloak` may pick the other pod, so
run `config credentials` again in the same pod (`kubectl -n keycloak exec -it <pod> ...`) when a
command says it is not signed in.

### Rotating the signing key

The gateway fetches the realm's public keys every 5 minutes and never on an unknown key id, so a
token signed with a key it has not fetched yet is refused. A key is therefore swapped in steps
(each command runs as `kubectl -n keycloak exec -it <pod> -- /opt/keycloak/bin/kcadm.sh ...
--config /tmp/kcadm.config`, signed in as above):

1. `get keys -r mcp`: `active.RS256` is the `kid` of the key that signs now; find it in `keys`
   and note its `providerId` and `providerPriority`.
2. Add a new RSA key provider, passive, with a priority above that one (the first generated key
   has 100, so 200; use a higher number at each rotation):
   `create components -r mcp -s name=rsa-<date> -s providerId=rsa-generated
   -s providerType=org.keycloak.keys.KeyProvider -s 'config.priority=["200"]'
   -s 'config.active=["false"]'`.
   A passive key signs nothing but is published at once (`/realms/mcp/protocol/openid-connect/certs`
   lists its `kid`).
3. Wait at least 10 minutes, so the gateway has fetched it, then make it active:
   `update components/<new id> -r mcp -s 'config.active=["true"]'`. Then, right away:
   `MCP_SMOKE_SECRET=... python modules/identity/tests/signing_key.py --kid <new kid>`. It asks
   for a token, checks that token is signed with the new key and that the gateway serves that same
   token. If it fails, make the new provider passive again (signing returns to the old key at
   once), wait another 10 minutes and repeat this step.
4. Wait at least 10 more minutes (access tokens live 5 minutes, plus clock skew), then make the old
   provider passive (`update components/<old id> -r mcp -s 'config.active=["false"]'`), and delete
   it later (`delete components/<old id> -r mcp`). Refresh tokens and offline sessions are signed
   with the realm's internal key, which this does not touch.

### Backups

Scheduled backups to object storage come with the platform's backup layer. Until then, take a
dump by hand from the primary:

```sh
umask 077
primary="$(kubectl -n keycloak get cluster keycloak-db -o jsonpath='{.status.currentPrimary}')"
part="$(mktemp keycloak.dump.XXXXXX)"
if kubectl -n keycloak exec "$primary" -c postgres -- pg_dump -Fc keycloak > "$part" \
    && mv "$part" keycloak.dump; then
  echo "dump written to keycloak.dump"
else
  rm -f "$part"
  echo "dump FAILED; keycloak.dump, if any, is an older one" >&2
  false
fi
```

The dump is readable only by you and replaces `keycloak.dump` only when `pg_dump` succeeded; a
failed run says so, leaves no partial file behind and ends with a failure status. Keep it as you keep any secret: it holds every
user and client secret.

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
- `cloud`: not yet. Federation with each company's identity provider (decision 0007) comes with
  a later layer.

## Upgrading from the development-mode version

Earlier versions of this module ran Keycloak in development mode with an embedded database on a
volume (`keycloak-data`). Its data is not carried over: the new version imports `realm.json` into
PostgreSQL, and users or clients added by hand must be added again. Every client signs in again.

A rolling update would briefly serve the old and the new realm side by side, each with its own
signing keys, so stop the old one first:

1. In your settings, add `postgres-operator` to `modules.enabled` and point `source.ref` at the
   new version, then run `make values` and `make flux`.
2. `flux suspend kustomization platform-identity`, then
   `kubectl -n keycloak scale deployment keycloak --replicas=0` and wait until the old pods are
   gone: `kubectl -n keycloak wait --for=delete pod -l app=keycloak --timeout=5m`. A
   reconciliation that was already running when you suspended can still set the old replica
   count back, so check that it held: `kubectl -n keycloak get deployment keycloak -o
   jsonpath='{.spec.replicas}'` prints `0` and `kubectl -n keycloak get pods -l app=keycloak`
   finds none. If not, scale down and wait again.
3. Apply both files (docs/modules.md). Wait until Flux has the new revision and the operator is
   installed:
   `kubectl -n flux-system get gitrepository platform -o jsonpath='{.status.artifact.revision}'`
   names the new ref, and
   `kubectl -n flux-system wait kustomization/platform-postgres-operator --for=condition=Ready --timeout=10m`
   returns.
4. Check once more that no `app=keycloak` pod runs, then
   `flux resume kustomization platform-identity` and run the acceptance check below. Tokens
   from the old realm stop working within 5 minutes, when the gateway fetches the new keys.

The old volume is left in place (it was never pruned); delete it once nothing on it is needed:
`kubectl -n keycloak delete pvc keycloak-data`.

## Tests

[tests/acceptance.py](tests/acceptance.py) checks a running identity module, read-only: both
database instances ready with a primary, both Keycloak replicas ready (which includes their
database pool), and each replica's current cache view holding exactly those replicas. The view
is read from each replica's log; on a replica that has run long enough for that line to rotate
out, the check fails rather than pass unverified (restarting that replica, one at a time, logs a
new view). It needs kubectl pointed at the cluster:

```sh
python modules/identity/tests/acceptance.py            # the current kubectl context
python modules/identity/tests/acceptance.py --context <name>
```

[tests/signing_key.py](tests/signing_key.py) is the probe for a signing-key rotation (above).

The gateway module's acceptance check ([../gateway/tests/acceptance.py](../gateway/tests/acceptance.py))
covers this module's side of sign-in: the issuer, PKCE, the redirect rules and closed registration.
