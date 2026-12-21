# access

Decides which tools each user may see and call on an MCP server. The gateway asks it before every
request to a server you protect, and passes on only the tools it names
([decision 0026](../../docs/decisions/0026-tool-access-decided-from-a-synced-directory.md)).

## What it installs

- Deployment `access` (two replicas, a PodDisruptionBudget) and its Service in namespace `access`.
  It runs [base/access.py](base/access.py) on the pinned Python image, as a non-root user with a
  read-only filesystem and no Kubernetes token.
- Every 20 seconds each replica reads the `mcp` realm's enabled users, their `company` and their
  groups, and your rules. It keeps them in memory only.
- A NetworkPolicy: only the gateway's pods reach it, and it reaches only the identity module.

It protects nothing until you attach a server ("Protect a server" below).

## When it refuses

| Situation | What a caller gets on a protected server |
|---|---|
| No allow for the tool, or a deny | The tool is not listed. A call fails as an unknown tool. |
| The user is disabled, has no company or several, or is in another company's group | No tools. |
| The company is suspended | No tools. |
| The last complete read of the realm began over 90 seconds ago | Every request is refused (503, then 403 once the replicas leave the Service). |
| `rules.toml` or `suspended.toml` is missing or invalid | Every request is refused, at the next read. |
| The service does not answer within two seconds | Every request is refused (403). |

A change of membership takes effect at the next read, or the one after it when the user is moved again
while that read runs. When more than 500 users change at once, those above
500 have no tools until a later read, 500 at a time. A changed rule also waits for the kubelet to
update the mounted file, usually under a minute.

## Needs and provides

Needs `identity` and `gateway`. Provides `tool-access`.

## Values

None.

## Yours: a Secret and a ConfigMap

Create both before enabling the module. Flux reports the module as not ready until the replicas have
read the rules and the realm.

The Secret `access-directory` holds the password of the module's client in Keycloak:

```bash
kubectl create namespace access
(
  set -euo pipefail
  umask 077
  dir="$(mktemp -d)"
  trap 'rm -f -- "$dir/client-secret"; rmdir -- "$dir"' EXIT
  openssl rand -hex 32 | tr -d '\r\n' > "$dir/client-secret"
  kubectl -n access create secret generic access-directory --from-file="$dir/client-secret"
)
```

The ConfigMap `access-rules` holds two files. `rules.toml` has the format of
[config/permissions.example.toml](../../config/permissions.example.toml). A rule covers its group and
every group below it, and a deny wins. `server` is the name of the server's `AgentgatewayBackend`.

```toml
[[rule]]
server = "inventory"
tool = "service_health"
group = "/acme/operations"
effect = "allow"
```

`suspended.toml` lists companies that get nothing, normally none:

```toml
companies = []
```

Try a rule before installing it with `python -m platformctl permissions`
([the gateway's README](../gateway/README.md#check-group-permissions-locally)). Then:

```bash
kubectl -n access create configmap access-rules --from-file=rules.toml --from-file=suspended.toml \
  --dry-run=client -o yaml | kubectl apply -f -
```

Whoever can change this ConfigMap decides who may use which tool. Keep it in your own repository, and
review changes to it.

## Installing

1. Create the Secret and the ConfigMap, then enable the module.
2. Sign in to a Keycloak pod with `kcadm.sh` as the
   [identity module's README](../identity/README.md#administration) shows. Then create the client:

   ```sh
   python -m modules.access.admin.client --pod <pod> apply
   ```

   The client `access-directory` can view the realm's users and groups and nothing else. `check`
   instead of `apply` only reads, and exits 1 when anything differs, including a right someone added.
   After changing the Secret, run `apply` again.
3. Wait for the replicas: `kubectl -n access rollout status deployment access`. The log says why when
   they stay unready, for example `"reason": "identity: answered 401"`. It never names a user.

### Protect a server

A server needs an `HTTPRoute` that leads to its `AgentgatewayBackend` only. For the backend
`inventory` behind the route `inventory`:

```sh
python -m modules.access.admin.policy --backend inventory --route inventory > .data/access-inventory.json
kubectl apply -f .data/access-inventory.json
kubectl -n agentgateway-system get agentgatewaypolicies tool-question-inventory tool-rule-inventory
```

Both policies must report `Accepted` and `Attached`. Then check with two users, one with a grant and
one without. The rule policy alone refuses every tool, so a server is never open in between. Deleting
`tool-rule-<backend>` opens the server's tools to every signed-in user, so delete it last.

Tool rules and approval checks from other policies on the same backend still apply: the gateway
combines them. It asks one external service per request, so another `extAuth` policy for this route
takes the question's place, and the server closes.

## Limits

- 20,000 enabled users, 5,000 groups and 32 MiB per answer from Keycloak. Above any of them the read
  fails and access ends; it is never cut short.
- Each read asks Keycloak once per group, so many groups lengthen it. A read that takes longer than 90
  seconds can never be current. Measured once on a workstation, with the pinned Keycloak on its
  development database: 4,990 users in 301 groups took 8 seconds the first time and 2.5 after that.
- Service accounts get no tools on a protected server. Its resources and prompts are closed.
- Suspending a company here does not end its sessions in Keycloak or calls already running.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet (decision 0010).

## Tests

- `tests/access_test.py` checks the decisions against `platformctl permissions` for 400 generated
  policies, and every refusal above. `tests/access_admin_test.py` checks the client tool, the two
  policies and the manifests.
- `python -m modules.access.tests.gateway_check` runs the rendered expressions and the service with the
  pinned gateway: permitted and forbidden callers, unusual requests, a service that is stale, stopped,
  slow or wrong. It also covers a tool marked for approval and an unprotected server beside it.
- `python -m modules.access.tests.identity_check` runs the client tool against the pinned Keycloak and
  this repository's realm. Then it follows one running service through changed users, groups, rules and
  secrets, and a stopped Keycloak.

Both checks use synthetic users in Docker networks without a connection to anything, and remove their
containers. They need the images they pin, already pulled, and the gateway check also needs the packages
under [workload verification](../gateway/README.md#verify-model-workload-tokens-from-a-local-signing-key-snapshot).
Neither covers the policies' attachment or the network policies, which need a cluster.
