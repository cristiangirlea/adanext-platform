# access

Decides which tools each user may see and call on an MCP server. The gateway asks it before every
request to a server you protect, and passes on only the tools it names
([decision 0026](../../docs/decisions/0026-tool-access-decided-from-a-synced-directory.md)). It saves a
record of each call before the call goes on
([decision 0027](../../docs/decisions/0027-audit-record-before-the-call.md)).

## What it installs

- StatefulSet `access` (two replicas, a PodDisruptionBudget) and its Service in namespace `access`.
  It runs [base/access.py](base/access.py) on the pinned Python image, as a non-root user with a
  read-only filesystem and no Kubernetes token.
- Every 20 seconds each replica reads the `mcp` realm's enabled users, their `company` and their
  groups, and your rules. It keeps them in memory only.
- A 10 GiB volume for each replica with its audit records. The volumes and the
  namespace stay when the module is removed; delete them by hand once you no longer need the records.
- Service `access-metrics` (9090): the space of each replica's audit volume and whether it can save
  records. It names no user, company or tool.
- CronJobs `access-copy-0` and `access-copy-1`, which copy the records outside the cluster, encrypted,
  once you give them a destination ("Copies outside the cluster" below). Their pods reach the cluster's
  DNS and TCP 443 on addresses outside the private ranges; nothing reaches them.
- ConfigMap `rules-access` in namespace `metrics`: the alerts below.
- A NetworkPolicy: only the gateway's pods reach the service, only the telemetry collector reads the
  metrics, and it reaches only the identity module.

It protects nothing until you attach a server ("Protect a server" below).

## When it refuses

| Situation | What a caller gets on a protected server |
|---|---|
| No allow for the tool, or a deny | The tool is not listed. A call fails as an unknown tool. |
| The user is disabled, has no company or several, or is in another company's group | No tools. |
| The company is suspended | No tools. |
| The last complete read of the realm began over 90 seconds ago | Every request is refused (503, then 403 once the replicas leave the Service). |
| `rules.toml` or `suspended.toml` is missing or invalid | Every request is refused, at the next read. |
| The record of a call cannot be saved within 1.5 seconds | The call is refused (503). Listing still works. |
| The service does not answer within two seconds | Every request is refused (403). |

A change of membership takes effect at the next read, or the one after it when the user is moved again
while that read runs. When more than 500 users change at once, those above
500 have no tools until a later read, 500 at a time. A changed rule also waits for the kubelet to
update the mounted file, usually under a minute.

## Needs and provides

Needs `identity`, `gateway` and `metrics`, whose namespace takes the alerting rules. Provides `tool-access`.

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

## Alerts

The metrics store evaluates [base/rules.json](base/rules.json) on what the
[telemetry](../telemetry/) module's collector reads; without that module nothing fires.

| Alert | Fires when |
|---|---|
| `AccessAuditVolumeNearlyFull` | an audit volume has a fifth of its space left, or less |
| `AccessAuditFailing` (critical) | for 2 minutes a replica cannot write its audit trail |
| `AccessAuditVolumeUnmeasured` | for 10 minutes a replica answers without its volume's space, so the first alert cannot see it |
| `AccessAuditCopyOverdue` | once copies outside the cluster are set up: for 2 hours a replica's copies have not held every record, or their time cannot be read |
| `AccessAuditCopyMissing` | for an hour one replica reports a time for its copies and another reports none, so that one's job never ran |
| `AccessReplicasMissing` | for 10 minutes fewer than 2 replicas answer, none at all included |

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
3. Wait for the replicas: `kubectl -n access rollout status statefulset access`. The log says why when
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

## Audit records

Each call to a protected server's tool leaves one JSON line on the volume of the replica that answered,
with the time, company, subject (the user's id in Keycloak), server, tool and `allowed` or `refused`.
Export one company's records from both replicas:

```sh
failed=0
for pod in access-0 access-1; do
  kubectl -n access exec "$pod" -- python -IB /program/trail.py /audit export --company acme \
    --from 2026-12-01 --to 2026-12-31 > "acme-$pod.part" && mv "acme-$pod.part" "acme-$pod.jsonl" ||
    { echo "$pod: failed, do not use acme-$pod.part" >&2; failed=1; }
done
[ "$failed" = 0 ]
```

Each export first checks the whole chain of that replica. At a changed, missing or moved record it prints
no records and ends with status 1. `verify` in place of `export ...` only checks. To see that the end was not cut off or the
chain rebuilt, compare the hash with the log: a `day closed` line there has the number and hash of each
day's last record.

An `allowed` record means that the call was permitted. The gateway may still refuse it for another reason, and its
access log has the outcome. The records name people by id, so restrict who may run `exec` in this
namespace.

- Records older than `ACCESS_AUDIT_DAYS` (180) are deleted at the first call of a new day. The number is
  in `base/access.yaml`. Once the trail is damaged nothing more is
  deleted, and the log says `"state": "damaged"` once a day.
- One record takes about 300 bytes, so 10 GiB holds some 30 million on each replica. A full volume
  refuses calls, and the log says `"event": "audit", "state": "failing"`. With the
  [telemetry](../telemetry/) module, `AccessAuditVolumeNearlyFull` fires while a fifth is still free, and
  `AccessAuditFailing` when a replica cannot save records. Give the volume more space, or lower
  `ACCESS_AUDIT_DAYS`.
- A replica does not start when its newest day of records is damaged. Keep the volume's files as
  evidence. To start a new trail, copy them out through a pod that mounts the volume, delete them all,
  `beginning.json` included, and restart the replica.
- The volumes are in the same cluster. Set up the copies below if you must keep the records beyond it.

### Copies outside the cluster

CronJobs `access-copy-0` and `access-copy-1` ([base/audit-copy.yaml](base/audit-copy.yaml),
[decision 0029](../../docs/decisions/0029-audit-copies-outside-the-cluster.md)) run every 15 minutes,
one for each replica, on the node of that replica. A run checks that the new records follow the last
copied one, encrypts them for a certificate of yours and uploads them to object storage. Neither the
cluster nor the storage can open a copy. Until you create the Secret the jobs do nothing.

1. Make a key pair, a bucket and the files `recipient.pem`, `rclone.conf` and `destination` as the identity
   module describes for its backups ([Copies outside the
   cluster](../identity/README.md#copies-outside-the-cluster)), with a destination of their own, such as
   `offsite:audit-records`. Whoever may read records need not be who may restore users, so use another
   key. A retention lock on the bucket is what keeps a record there even from someone who holds the
   cluster.
2. Create the Secret, run one job and read its log. The Secret holds these three files and nothing else;
   the job refuses any other:

```sh
(
  set -e
  kubectl -n access create secret generic access-audit-copy \
    --from-file=recipient.pem --from-file=rclone.conf --from-file=destination
  job="access-copy-0-$(date +%s)"
  kubectl -n access create job --from=cronjob/access-copy-0 "$job"
  # The job ends by itself within 30 minutes, complete or failed.
  while end="$(kubectl -n access get job "$job" -o jsonpath='{.status.conditions[*].type}')"; do
    case "$end" in
      *Complete* | *Failed*) break ;;
    esac
    sleep 5
  done
  kubectl -n access logs --prefix -l "job-name=$job" --all-containers --ignore-errors --tail=-1 || true
  case "$end" in
    *Complete*) echo "copy job complete" ;;
    *) echo "copy job FAILED" >&2; exit 1 ;;
  esac
)
```

The log says `the destination has every record up to` a number; a complete job without that line copied
nothing. A copy is named
`<replica>/<day>/<day>.<first record>-<last record>.<last hash>.<certificate>.<copy>.jsonl.cms`; `<copy>`
differs each time, so no run ever writes over an existing copy. A run that fails leaves the records for the
next one, and what it did send stays, also a copy that was cut short. A long gap goes out over several runs,
at most 256 MiB of records in each. A Secret with neither `recipient.pem` nor `destination` fails the job but
starts no alert, and an empty one counts as none, so read the log of that first run.

Each run checks every record of the newest day, and the last record of each day before it. When one is not
the record that was copied, the job copies that whole day again, and the changed days after it, and says so
in its log. The earlier copies stay, so a changed record shows when they are opened. A write that
failed on a broken disk can cause the same.

**Open the copies** of one replica where the private key is. Download its folder, then, with a checkout
of this repository:

```sh
python modules/access/base/audit_copy.py open --key audit-key.pem --out opened access-0
python modules/access/base/trail.py opened verify
```

The first command joins the copies into the days they came from and checks the result. It names every copy
that does not open, holds other records than its name says, or differs from the joined records, and then ends
with status 1; the days it joined are still there. It also ends so when the copies do not begin at record 1.
If the earlier records had expired, give the number they should begin at with `--first`: the log of the first
run names it. `verify`, or `export` as above, reads the result. Compare
the hash it prints with the log.

**Another destination or key.** When `destination` or the certificate changes, the next runs copy every record
that is still in the cluster again, so the new place or key has them all. The job compares only the text of
`destination`: give a new place a new name there, also when only `rclone.conf` changes. Open the copies of one
certificate at a time, each with its own key.

From the first run with a Secret, `AccessAuditCopyOverdue` watches each replica, and goes on if the Secret
disappears. To stop copying for good, delete the Secret and then, for both replicas,
`kubectl -n access exec access-0 -- rm /audit/copied/state.json`.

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
  policies and the manifests, and `tests/access_trail_test.py` the audit records.
- `python -m modules.access.tests.gateway_check` runs the rendered expressions and the service with the
  pinned gateway: permitted and forbidden callers, unusual requests, a service that is stale, stopped,
  slow or wrong. It also covers a tool marked for approval, an unprotected server beside it, and that each
  record is written before the server sees the call.
- `python -m modules.access.tests.identity_check` runs the client tool against the pinned Keycloak and
  this repository's realm. Then it follows one running service through changed users, groups, rules and
  secrets, and a stopped Keycloak.

- `tests/access_audit_copy_test.py` covers the copies outside the cluster: failed uploads, days that changed
  or expired, damaged trails and the joined result. `python -m modules.access.tests.audit_copy_check` runs
  the job's own steps in their pinned images against a local object store, and opens what arrived.

These checks use synthetic users in Docker networks without a connection to anything, and remove their
containers. They need the images they pin, already pulled, and the gateway check also needs the packages
under [workload verification](../gateway/README.md#verify-model-workload-tokens-from-a-local-signing-key-snapshot).
None covers the policies' attachment, the network policies or the schedules, which need a cluster.
