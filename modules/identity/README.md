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
- The database's write-ahead log shares each instance's 1 GiB volume with the data, so the module
  sets every limit on it: `max_wal_size` 256 MB between checkpoints, `min_wal_size` 80 MB,
  `wal_keep_size` 128 MB kept for replicas, and `max_slot_wal_keep_size` 256 MB, the most a
  replica's slot keeps for a replica that has stopped or fallen behind. `max_wal_size` is a target,
  not a hard limit. What a replica's slot or `wal_keep_size` still needs is kept behind each
  checkpoint, and new WAL piles up on top of it until the next one, so the module budgets their
  sum, 512 MB, for the log; at that budget the data and PostgreSQL's other files have the other
  512 MB. Under constant writes on the pinned image the log peaked at 321 MB, both while a replica
  streamed and after it stopped and lost its slot; a long burst during a slow checkpoint can go
  past the budget. Once a replica's slot
  holds more than 256 MB, the primary's next checkpoint drops the slot and removes WAL the replica
  still needs instead of keeping it, and that replica cannot stream again until it is rebuilt ("A
  replica that fell too far behind" below). The operator archives no WAL until a backup store is
  configured, so archiving holds none back; the backup layer bounds its own.
  `tests/identity_wal_test.py` keeps these settings and the volume size together.
- Flux never prunes the namespace, the database, its NetworkPolicy or the backups' volume, so
  removing the module keeps the users, their backups and the `keycloak-admin` Secret, still closed
  to other pods. To remove them too, delete the namespace by hand (`kubectl delete namespace keycloak`) after the module is
  gone.
- The realm, imported once from [base/realm.json](base/realm.json); an existing realm is never
  overwritten, so later changes are made with `kcadm.sh` (below) or by a new realm import.
  - Client `mcp-clients`: public, PKCE (S256) required, redirects only to `localhost` and
    `127.0.0.1`. MCP clients sign in with it.
  - Clients `mcp-smoke` and `mcp-smoke-noaud`: client credentials, no user, for the gateway's
    acceptance check. `mcp-smoke`'s tokens live 10 seconds.
  - Scope `mcp` adds the gateway's audience (`https://mcp.<domain>/mcp`), the user's `company` and
    their `groups` to access tokens; access tokens live 5 minutes, offline sessions at most 30
    days. `groups` lists every group the user is in by its full path (`/acme/sales/emea`), so a
    rule for `/acme/sales` can also match the groups below it; a user in no group has no `groups`
    claim at all.
  - Anonymous client registration and self sign-up are off, and no client takes the password
    grant (Keycloak's built-in `admin-cli` included): users sign in only through a browser.
- Certificate `auth-tls` for `auth.<domain>`, from the issuer `platform` (the certificates
  module), which cert-manager renews.
- On the `local` profile, a stand-in company to sign in through (below).
- NetworkPolicies: only Traefik (`kube-system`), the gateway controller, which fetches the
  signing keys (`agentgateway-system`), the dashboards module's Grafana, which exchanges its
  sign-in codes and reads keys and user info (`dashboards`), and Keycloak itself (for a company
  whose provider is one of its own realms) reach Keycloak's HTTP port; only the other Keycloak pods
  reach its cache ports (7800, 57800); only Keycloak, the two backup jobs, the other database instance
  and the operator (`cnpg-system`) reach PostgreSQL. Nothing reaches the backup job, which reaches
  only the cluster's DNS and the database's instances (5432). The job that copies backups out
  reaches those too and, for its destination, TCP 443 on the same outside addresses as Keycloak. Only the telemetry module's collector
  reaches the metrics ports
  (Keycloak's management port 9000, each database instance's 9187). Keycloak itself reaches only
  the cluster's DNS, its other replicas (8080, 7800, 57800), its database's instances (5432) and,
  for the companies' providers, TCP 443 on addresses outside the private, shared, loopback and link-local ranges; any other connection it opens is
  refused (decision 0019). The policy filters addresses and the port, not the protocol. A company provider on a private network or
  another port needs an egress rule added in your profile.
- Headless Services `keycloak-metrics` (9000) and `keycloak-db-metrics` (9187) that name every
  ready Keycloak replica and every ready database instance, for the telemetry module's health jobs
  `identity` and `identity-database`. A replica that loses its database, or an instance that is
  stopped or fenced, fails its readiness check and leaves the name, so the alerts count ready
  replicas. Its README lists the alerts on them.
- A daily verified backup of the database to a volume of its own ("Backups" below), and a job that
  copies it outside the cluster, encrypted, once you give it a destination ("Copies outside the
  cluster" below).
- `keycloak-db-monitoring`, two monitoring queries the operator runs in each instance:
  `cnpg_pg_wal_receiver_streaming` is 1 while a replica streams from the primary (always 1 on the
  primary) and 0 when its WAL receiver is missing, waiting or restarting;
  `cnpg_identity_backup_verified_seconds` is when the newest verified backup was taken, and
  `cnpg_identity_backup_copy_data_seconds` the same for the newest copy outside the cluster.

## Local database storage

New claims on k3d request `volumeType: local` from the local-path provisioner through
the database cluster's inherited annotations. This selects the Local volume plugin,
which reports filesystem statistics to the kubelet. The default hostPath plugin does
not report them. A 1 GiB request does not impose a quota on the node's disk.

Existing volumes keep their type. Inspect the bound volumes with `kubectl get pv` and
the database claims with `kubectl -n keycloak get pvc`. A volume whose driver provides no
statistics triggers the [missing-measurement warning](../telemetry/README.md#identity-database-space).
Plan a backed-up migration to storage with volume statistics before relying on the space
alert. Do not delete database claims to change their type.

## Administration

The public host serves only the realm `mcp` (`/realms/mcp/...` and its RFC 8414 metadata), on
`local` the stand-in company's realm (`/realms/demo-company/...`), and the sign-in page's assets
(`/resources/...`). The admin console and the `master` realm are not on it,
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

### Adding a company

Each company signs in through its own OpenID Connect provider, brokered by this realm (decision
0007). A platform administrator links the provider to exactly one company; every sign-in through
it sets the user's `company` attribute, and so the `company` claim in the gateway's tokens, from
that link, whatever the provider sends. A brokered user is `<company>.<subject>`: accounts are
never linked by email or by the user, and a first sign-in whose username or email already exists
is refused. One issuer serves one company, and a company keeps its issuer.

A company's name is lowercase letters, digits and dashes, starting with a letter and not ending
with a dash, at most 40 characters: it is also the provider's alias. `unknown` is reserved: the gateway's metrics, traces
and access log label a call without a company `unknown`, so a company of that name would be counted
with them. The tool refuses it, and so does the `company` attribute.

Email addresses are unique in the realm, so a first sign-in is also refused when the provider
sends an address another account already has. A provider that sends addresses that are not its
own people's can therefore keep those people (of any company) from signing in for the first time:
link only providers that send their own users' addresses, and `disable` one that does not.

1. At the company's provider, register a confidential client for the platform that authenticates
   with `client_secret_post`, with the redirect URI
   `https://auth.<domain>/realms/mcp/broker/<company>/endpoint`, and require MFA there. Its
   issuer must sign in only that company's people: a per-company issuer, never one many
   organisations share, since everyone it signs in becomes a member of the company. Its
   subjects (`sub`) must be plain text without `$` or `\`; Keycloak lowercases usernames, so two
   subjects that differ only in case cannot both sign in (the second is refused).
2. Put its client secret in Secret `keycloak-vault` under the key `mcp_<company>`. Keycloak reads
   it as a file and never stores it. Keep the Secret SOPS-encrypted in your own repository, or
   create it from a file so the secret never appears on a command line:

   ```bash
   f="$(mktemp)"                       # a new file only you can read
   IFS= read -rs secret && [ -n "$secret" ] && printf '%s' "$secret" > "$f" \
     && kubectl -n keycloak create secret generic keycloak-vault --from-file=mcp_acme="$f"
   unset secret; rm -f "$f"            # paste the secret, then Enter; nothing is created if empty
   ```

   When the Secret exists, add the key with `kubectl -n keycloak edit secret keycloak-vault` (values there are base64). The
   pods see a new key eventually (the kubelet's sync, usually within a minute or two).
3. Sign in with `kcadm.sh` in one pod (above), then link the provider with
   [admin/companies.py](admin/companies.py) against that pod, and switch it on:

   ```sh
   python modules/identity/admin/companies.py --pod <pod> link --company acme \
     --issuer https://login.example.invalid/acme --client-id platform --display-name "Acme"
   python modules/identity/admin/companies.py --pod <pod> enable --company acme
   python modules/identity/admin/companies.py --pod <pod> list
   ```

   `link` checks everything before it writes: the company's name, the issuer (https, no query or
   comma), that no other company has that issuer and this company no other one, that the
   provider's discovery document names the same issuer, and that the link holds no mappers but
   its own. Then it prepares the realm (below), and creates the link disabled or brings an
   existing one back to what it must be, keeping it enabled or disabled as it was; an enabled link
   whose mappers were changed must be disabled before `link` repairs it. `enable` switches a link
   on only when it is complete: its two mappers, its vault key, passing `max_age` on
   for clients that request it, the first sign-in flow, and the
   secret file readable and not empty in every Keycloak pod (checked with `test`; the secret
   is never read).
   Both are safe to run again: they change only what differs. Run one administrator's change at a
   time.

`prepare` (run by `link`, or alone before giving a local account a `company`) sets up the realm:
the `company` attribute, which only administrators can set; the `company` and `groups` claims in the `mcp`
scope (also on a realm imported before this version); the `auth_time` claim in the `basic`
scope, which tools marked for approval read (decision 0021); the first sign-in flow
`broker-first-login`, which only creates accounts; and self-service account linking switched off
(the `idp_link` action), so no user can attach another company's provider to an account.

A company's departments and teams are groups under one top-level group named after the company:
`/acme`, `/acme/sales`, `/acme/sales/emea`. Put a user only in their own company's groups. A rule
that grants something to a group must also check the `company` claim, so that a user placed in
another company's group by mistake gains nothing there. Membership in an issued token is a
snapshot. A removal takes effect in newly issued tokens. Permission decisions still require
current membership from the directory ([decision 0023](../../docs/decisions/0023-group-paths-in-access-tokens.md)).

Only platform administrators change a link. A company that rotates its signing keys needs nothing
here (the link reads them from the provider's key URL); one that moves its endpoints needs `link`
run again. Moving a company to another issuer is a migration, not a link: the accounts belong to
the old issuer's subjects, so remove the company's users and the old link first, or ask how to
carry the accounts over. `disable --company acme` stops new sign-ins through a link; sessions
already open go on refreshing until they end or are signed out, so sign the company's users out
too when they must lose access now (decision 0009).

### The stand-in company (local profile)

On `local`, Keycloak also holds the realm `demo-company`
([profiles/local/demo-company.json](profiles/local/demo-company.json)): a company's own identity
provider, for trying company sign-in without an outside service. It is imported once, like `mcp`.
- A fresh sign-in there asks for a password and a one-time password from an authenticator app. A
  user without one sets it up at their first sign-in, however the account was created. No client
  of the realm takes a password alone (the password grant is off, `admin-cli` included).
- Its client `platform` accepts only the `mcp` realm's broker endpoint for `demo-company`, with
  PKCE.
- Keycloak generates the client's secret when it imports the realm and keeps it in that realm; it
  is in no committed file, and the `mcp` realm's link reads its copy from the vault.
- `demo-company` is a reserved realm name on `local`. A realm of that name that already exists is
  kept as it is, never re-imported: check it before an upgrade that changes the file.
- Keycloak calls the realm's token, key and userinfo endpoints on its own Service
  (`--same-keycloak`), so it needs no DNS entry for `auth.<domain>` and trusts no extra CA;
  browsers still use `https://auth.<domain>/realms/demo-company`.

Link it as any company (above), in one pod you signed in to with `kcadm.sh`: (in Git Bash, put
`MSYS_NO_PATHCONV=1` in front of each `kubectl exec` so its container paths stay as they are;
step 1 does it itself):

1. Copy the client's secret into the vault without showing it. This adds the key to Secret
   `keycloak-vault`, or creates the Secret, says whether it worked and ends with a failing status
   when it did not:

   ```bash
   pod=<pod>
   # MSYS_NO_PATHCONV: Git Bash would rewrite the container paths; elsewhere it changes nothing.
   k() { MSYS_NO_PATHCONV=1 kubectl -n keycloak exec "$pod" -- /opt/keycloak/bin/kcadm.sh "$@" -r demo-company --config /tmp/kcadm.config; }
   f="$(mktemp)"
   if id=$(k get clients -q clientId=platform --fields id --format csv --noquotes) && [ -n "$id" ] \
     && secret=$(k get "clients/$id/client-secret" --fields value --format csv --noquotes) && [ -n "$secret" ]; then
     if kubectl -n keycloak get secret keycloak-vault >/dev/null 2>&1; then
       printf '{"data":{"mcp_demo-company":"%s"}}' "$(printf '%s' "$secret" | base64 | tr -d '\n')" > "$f" \
         && kubectl -n keycloak patch secret keycloak-vault --type merge --patch-file "$f"
     else
       printf '%s' "$secret" > "$f" \
         && kubectl -n keycloak create secret generic keycloak-vault --from-file=mcp_demo-company="$f"
     fi
   else
     false
   fi
   ok=$?; unset secret; rm -f "$f"
   if [ "$ok" -eq 0 ]; then echo "vault key mcp_demo-company: set"; else echo "vault key mcp_demo-company: NOT set" >&2; (exit "$ok"); fi
   ```

2. Add a user; `set-password` asks for the password:

   ```sh
   kubectl -n keycloak exec -it <pod> -- /opt/keycloak/bin/kcadm.sh create users -r demo-company \
     -s username=alice -s email=alice@example.invalid -s firstName=Alice -s lastName=Example \
     -s emailVerified=true -s enabled=true --config /tmp/kcadm.config
   kubectl -n keycloak exec -it <pod> -- /opt/keycloak/bin/kcadm.sh set-password -r demo-company \
     --username alice --config /tmp/kcadm.config
   ```

3. Link it (which prepares the `mcp` realm first, as `prepare` does) and switch it on:

   ```sh
   python modules/identity/admin/companies.py --pod <pod> link --company demo-company \
     --issuer https://auth.<domain>/realms/demo-company --client-id platform \
     --display-name "Demo company" --same-keycloak
   python modules/identity/admin/companies.py --pod <pod> enable --company demo-company
   ```

4. Sign in at `https://auth.<domain>/realms/mcp/account` with "Demo company". The first sign-in
   sets up the one-time password, and creates the platform account `demo-company.<subject>` with
   `company` set to `demo-company`.
5. Run the broker check (Tests).

The link and the realm's client both name `auth.<domain>`, so a domain change moves the company to
another issuer: a migration (Adding a company). Disable the link and remove its users and the link.
The realm is not imported again, so point its client at the new broker endpoint yourself (`<id>`
as in step 1):

```sh
kubectl -n keycloak exec <pod> -- /opt/keycloak/bin/kcadm.sh update clients/<id> -r demo-company \
  -s 'redirectUris=["https://auth.<new domain>/realms/mcp/broker/demo-company/endpoint"]' \
  --config /tmp/kcadm.config
```

Then link it again with the new issuer and switch it on (step 3).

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

CronJob `keycloak-backup` ([base/backup.yaml](base/backup.yaml), [base/backup.sh](base/backup.sh),
[decision 0025](../../docs/decisions/0025-scheduled-identity-backups.md)) backs the database up every
day at 02:17 UTC to a volume of its own, claim `keycloak-backup`; a run missed while the cluster
was off starts when it is back. Each run:

1. takes the volume's lock, so a second run, made by hand or not, fails and changes nothing;
2. dumps the database (`pg_dump`, custom format) from any ready instance to a hidden name;
3. restores that file into a throwaway PostgreSQL inside its own pod, without a TCP port, and
   checks that this run's own row came back, and the realm `mcp` with its clients, its users
   (service accounts included) and the active signing keys the source had;
4. only then writes the checksum and gives the dump its name, `keycloak-<UTC time>.dump`;
5. removes older dumps beyond the newest seven and records the time in the database's schema
   `platform_backup`, which Keycloak does not use.

A run that fails is tried twice more, then waits for the next day. One that fails before step 4
leaves no dump behind and removes none, so a full volume or a broken database never costs a good
backup. A wrong change made in the realm is backed up like any other: after seven runs only dumps
with the change are left. A stored dump that
no longer matches its checksum is renamed to `.damaged` (`.damaged.1` and so on if that exists), does
not count as one of the seven, and is never deleted for you. Files with any other name are left
alone. The alert `IdentityBackupOverdue` fires when the newest verified backup is
more than 26 hours old or dated in the future, or none is reported, for an hour.

**Run one now.** Do this right after installing the module: until the first backup, the alert
fires and, on storage that waits for a pod, the claim is `Pending`.

```sh
(
  set -e
  job="keycloak-backup-$(date +%s)"
  kubectl -n keycloak create job --from=cronjob/keycloak-backup "$job"
  # The job ends by itself within 30 minutes, complete or failed.
  while end="$(kubectl -n keycloak get job "$job" -o jsonpath='{.status.conditions[*].type}')"; do
    case "$end" in
      *Complete*) echo "backup complete"; exit 0 ;;
      *Failed*) break ;;
    esac
    sleep 5
  done
  kubectl -n keycloak logs --prefix -l "job-name=$job" --tail=20 || true
  echo "backup FAILED" >&2
  exit 1
)
```

**List the backups and copy one out.** [admin/backup-reader.yaml](admin/backup-reader.yaml) is a pod
that mounts the volume read-only and ends by itself after an hour:

```sh
kubectl apply -f modules/identity/admin/backup-reader.yaml
kubectl -n keycloak wait --for=condition=Ready pod/keycloak-backup-reader
kubectl -n keycloak exec keycloak-backup-reader -- ls -l

name=keycloak-20260101T021700Z.dump   # one from the list
(
  set -e
  umask 077
  # A new folder: it fails rather than write over a copy you already have.
  mkdir "$name.copy"
  cd "./$name.copy"
  for f in "$name" "$name.sha256"; do
    kubectl -n keycloak exec keycloak-backup-reader -- cat "$f" > "$f"
  done
  [ "$(cat "$name.sha256")" = "$(sha256sum < "$name" | cut -d ' ' -f 1)  $name" ]
  echo "copied and checked"
)
```

**Restore one.** This replaces every user, company link, client and signing key with the dump's, and
nobody can sign in while it runs. Copy the dump out first: later runs expire old ones. From the
repository root, with the reader pod running:

```sh
(
  set -e
  restore="$(cat modules/identity/admin/restore.sh)"
  flux suspend kustomization platform-identity
  kubectl -n keycloak patch cronjob keycloak-backup -p '{"spec":{"suspend":true}}'
  kubectl -n keycloak scale deployment/keycloak --replicas=0
  kubectl -n keycloak wait --for=delete pod -l app=keycloak --timeout=5m
  kubectl -n keycloak exec -i keycloak-backup-reader -- bash -c "$restore" restore "$name"
  echo "RESTORED $name; now start Keycloak"
)
```

[admin/restore.sh](admin/restore.sh) waits up to 30 minutes for a running backup, keeps new ones out
until it ends, checks the dump's checksum and restores in one transaction. The block stops at the
first failure and leaves Keycloak stopped. Without the line `RESTORED`, treat it as not restored: fix
what it reports and run it again (repeating is safe), or, if the script itself said the database was
not changed, go on with the old data. After `pg_restore failed` it may be either: run it again. Either way, start the platform again:

```sh
(
  set -e
  kubectl -n keycloak scale deployment/keycloak --replicas=2
  kubectl -n keycloak rollout status deployment/keycloak
  kubectl -n keycloak patch cronjob keycloak-backup -p '{"spec":{"suspend":false}}'
  flux resume kustomization platform-identity
  kubectl -n keycloak delete pod keycloak-backup-reader
)
```

To restore a copy of your own, check it as above and send it in: replace the `exec` line with
`kubectl -n keycloak exec -i keycloak-backup-reader -- bash -c "$restore" restore - "$(cut -d ' ' -f 1 "$name.copy/$name.sha256")" < "$name.copy/$name"`. On a
new cluster run one backup first, which creates the lock the restore takes.

Then run a backup: the restored database carries the older backup's time. If signing keys changed
since the dump, tokens issued meanwhile stop working and users sign in again. Restore into the
Keycloak version the dump came from, or a newer one, which upgrades the tables when it starts.

**What this does not cover.**

- The volume is in the same cluster, and on k3d on the same disk, as the database. It survives a
  mistake or a damaged database, not the loss of the cluster or disk. For that, set up the copies
  below.
- Changes since the last backup, up to a day of them, are lost in a restore.
- The Secrets `keycloak-admin` and `keycloak-vault` are not in the database: keep them as the
  section on Secrets says.
- A dump holds password hashes, client secrets and private signing keys, unencrypted. Whoever can
  start a pod in namespace `keycloak`, or read the node's disk, can read it. Encrypt every copy
  you take and give it to nobody who may not sign tokens as this platform.

Flux never prunes the claim, so the dumps outlive the module; deleting the claim or the namespace
deletes them. If the volume is full, copy out and remove `.damaged` files first; k3d's volumes
have no quota, so there it is the node's disk that is full. The reader pod cannot delete. To
remove a file, start it with a writable volume (delete a running reader first):

```sh
sed '/mountPath: \/backups/s/, readOnly: true//' modules/identity/admin/backup-reader.yaml | kubectl apply -f -
```

#### Copies outside the cluster

CronJob `keycloak-backup-copy` ([base/backup-copy.yaml](base/backup-copy.yaml),
[base/backup-copy.sh](base/backup-copy.sh),
[decision 0028](../../docs/decisions/0028-encrypted-backup-copies-outside-the-cluster.md)) runs every
day at 03:17 UTC. It encrypts the newest verified dump for a certificate of yours and uploads it to
object storage. The private key stays with you, so neither the cluster nor the storage can open a
copy. Until you create its Secret it does nothing.

**1. Make the key, away from the cluster.** Keep `backup-key.pem` and its passphrase where the loss of
the cluster does not reach them. Without them no copy can be opened. Each key gets a folder of its own, so a
new one never replaces the key of older copies:

```sh
(
  set -e
  umask 077
  folder="backup-key-$(date +%Y%m%d-%H%M%S)"
  mkdir "$folder"
  openssl req -x509 -newkey rsa:4096 -days 3650 -subj "/CN=identity backups" \
    -keyout "$folder/backup-key.pem" -out "$folder/recipient.pem"
  echo "made $folder"
)
```

**2. Make a bucket** on another provider, or at least in another account, with versioning or a
retention lock, and expire old copies with the storage's own lifecycle rule: the job never removes
one. Give the job credentials that may write, list and read in this bucket and nothing else; it
needs no right to delete. The endpoint must answer HTTPS on port 443 at an address outside the
private ranges. For storage inside your network, add an egress rule in your profile.

**3. Describe it** in two files. `rclone.conf` holds one remote in
[rclone's format](https://rclone.org/s3/), and `destination` names that remote and the bucket or
folder:

```sh
(
  umask 077
  cat > rclone.conf <<'EOF'
[offsite]
type = s3
provider = Other
endpoint = https://objects.example.invalid
region = example
access_key_id = REPLACE
secret_access_key = REPLACE
no_check_bucket = true
EOF
  echo 'offsite:identity-backups' > destination
)
```

**4. Create the Secret, run the job once and read its log.** Copy `recipient.pem` here from the key's folder,
never the key itself. The Secret holds these three files and nothing else; the job refuses any other:

```sh
(
  set -e
  kubectl -n keycloak create secret generic keycloak-backup-copy \
    --from-file=recipient.pem --from-file=rclone.conf --from-file=destination
  job="keycloak-backup-copy-$(date +%s)"
  kubectl -n keycloak create job --from=cronjob/keycloak-backup-copy "$job"
  # The job ends by itself within an hour, complete or failed.
  while end="$(kubectl -n keycloak get job "$job" -o jsonpath='{.status.conditions[*].type}')"; do
    case "$end" in
      *Complete* | *Failed*) break ;;
    esac
    sleep 5
  done
  kubectl -n keycloak logs --prefix -l "job-name=$job" --all-containers --ignore-errors --tail=-1 || true
  case "$end" in
    *Complete*) echo "copy job complete" ;;
    *) echo "copy job FAILED" >&2; exit 1 ;;
  esac
)
```

The log says `is at the destination`; a complete job without that line copied nothing. Then delete `rclone.conf` from your disk.

From the first run with a Secret, the alert `IdentityBackupCopyOverdue` fires when the data in the newest
copy is more than 28 hours old, or when none arrived 28 hours after the setup. It goes on if the Secret
disappears. A Secret with neither `recipient.pem` nor `destination` fails the job but starts no alert,
and an empty one counts as none, so read the log of that first run. Backups leave this state out, so a
restore neither stops nor starts the copies; on a new cluster, create the Secret again. To stop copying
for good, delete the Secret and then the row that asks for copies:

```sh
primary="$(kubectl -n keycloak get pod -o name -l cnpg.io/cluster=keycloak-db,cnpg.io/instanceRole=primary)"
kubectl -n keycloak exec "$primary" -c postgres -- psql keycloak -c 'DELETE FROM platform_copy.status'
```

A copy is named `keycloak-<UTC time>.dump.<certificate>.<copy>.cms`. `<certificate>` is the first 16
digits of the certificate's SHA-256, so it says which key opens it
(`openssl x509 -in recipient.pem -outform DER | sha256sum`). For a new key, repeat step 1, replace
`recipient.pem` in the Secret and keep the old key's folder as long as its copies. `<copy>` differs each time, so no
run ever writes over an existing copy. If one arrives cut short, the run fails, and the next one sends
another beside it.

**Open a copy.** Download it with your storage's own tool, then, where the key is:

```sh
(
  set -e
  umask 077
  opened="$(mktemp -d opened.XXXXXX)"
  openssl cms -decrypt -binary -inform DER -in "$copy" -inkey backup-key.pem -out "$opened/keycloak.dump"
  sha256sum "$opened/keycloak.dump"
)
```

The dump is readable only by you. Then restore it as above, with the sum: `restore - <sum>`. Practise this
once, before you need it.

The encryption shows a damaged copy, but anyone with the certificate could make another. While the cluster is
there, compare the sum with the one in the log of the job that sealed it, or with the dump's checksum on the
volume. After the cluster is lost, neither is left. A retention lock or versioning keeps what the job wrote,
but does not say who wrote a copy: anyone who held the job's credentials could have added one, also on the same
day, and the bucket's own log would show the same name for both. To know a copy for the platform's own even
then, keep the logged sums in a place the cluster cannot reach. Without them, restoring a copy means trusting
everyone who could write to the bucket.

#### A dump by hand

This needs no volume and no job, only a running database. Take one from the primary:

```sh
umask 077
primary="$(kubectl -n keycloak get cluster keycloak-db -o jsonpath='{.status.currentPrimary}')"
part="$(mktemp keycloak.dump.XXXXXX)"
if kubectl -n keycloak exec "$primary" -c postgres -- pg_dump -Fc --exclude-schema=platform_copy keycloak > "$part" \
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

#### Check a restore in isolation

From the repository root, run the following check with Python 3.11 or newer and a local
Docker engine for Linux amd64. Cache the three images once. The drill runs offline and
never pulls an image. It resolves the active Docker context once and uses the same local
Unix socket or Windows named pipe through cleanup. Remote endpoints are unsupported.

```sh
docker pull --platform linux/amd64 ghcr.io/cloudnative-pg/postgresql:18.7-minimal-trixie@sha256:549fb90bb0f5ec531b2e26fb3181f94f616e57d3e9661437522f0532860672c9
docker pull --platform linux/amd64 quay.io/keycloak/keycloak:26.8.2@sha256:b12c63c23040beff917078db3d32acfefae21383dc96362cd4b47dd7a9e3ec43
docker pull --platform linux/amd64 docker.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
python -m modules.identity.tests.restore
```

The check takes no arguments. It creates a random synthetic realm and records a digest
of its discovery issuer and public RSA signing keys. It stops the identity server, takes
a custom-format dump and removes the source containers. A fresh installation must serve
its master realm and return HTTP 404 for the synthetic realm. The check then creates a
third empty database and a new application role, restores with `pg_restore` in one
transaction and verifies table ownership. Keycloak starts without an import and must
return the original issuer and public signing keys.

Each installation shares a private loopback network between its three unprivileged
containers. There are no published ports or host mounts. The dump stays in process
memory, PostgreSQL data stays on temporary memory-backed storage and the disposable
Keycloak container builds its local distribution on startup. The check removes its
containers on exit and fails if it cannot confirm removal. If interrupted, inspect
`docker ps -a --filter label=identity-restore` before removing any leftovers.

A second check runs the scheduled backup's own script the same way, with the same images. It
damages and truncates dumps, takes the realm, its users and its active key away, fills the volume,
starts two runs at once, lets a dump expire, and restores with
[admin/restore.sh](admin/restore.sh) over a damaged realm, which Keycloak must then serve:

```sh
python -m modules.identity.tests.backup
```

A third check runs the copy job's own script against a local object store on the same loopback:
without a Secret, with one, twice, with a new certificate, a copy cut short, refused credentials,
a private key in the wrong place and a damaged dump. It opens a copy with the private key and
restores it. No cloud account is involved:

```sh
docker pull rclone/rclone:1.76.1@sha256:62dae32d3bf7a5d665b6bdb184ae8a154f94a4ef3481de0172d9f25768166134
python -m modules.identity.tests.backup_copy
```

No check runs on a cluster yet. Still to be confirmed there: the schedule, the claim's first
binding and Flux's readiness, the network policies, the restore steps above, and the backup's time
arriving in the metrics store through the operator's exporter.

A pass verifies this dump format and the synthetic realm with these image versions.
It leaves real backups, logins, sessions, the operator, scheduled recovery and
cluster failover untested. Never supply an existing database or dump to these checks.

### A replica that fell too far behind

A database replica that is stopped, or cannot keep up, while the primary writes more than 256 MB
of WAL can lose its replication slot at the primary's next checkpoint, so that the primary's
volume does not fill. That replica cannot stream again, and its log says it can no longer access
its replication slot. Keycloak keeps working on the primary. The telemetry module's alerts show
it in one of three ways:

- `IdentityDatabaseReplicaNotStreaming`, when the collector scrapes the replica and it reports 0
  for 5 minutes;
- `IdentityDatabaseInstanceDown`, when its metrics answer but report PostgreSQL down;
- `IdentityReplicasMissing`, when it is not ready or does not answer the collector for 10 minutes.

[admin/replica.py](admin/replica.py) checks it and rebuilds it: it deletes the replica's volume
claim and pod, and the operator creates a new replica copied from the primary. `check` changes
nothing; a replica that lost its slot shows `in recovery yes, streaming receivers 0`, or
`PostgreSQL does not answer`:

```sh
python modules/identity/admin/replica.py check
python modules/identity/admin/replica.py rebuild --replica keycloak-db-2
```

`rebuild` refuses unless the pod it is given is the cluster's one replica, neither its current nor
its target primary, not streaming, and the cluster has no fence. It then fences the replica (the
operator stops its PostgreSQL, so it can no longer be promoted), waits until its PostgreSQL has
stopped, checks the primaries again, deletes, and lifts the fence it set, and only that one,
whatever happened. It deletes nothing when a check fails, and exits 1 with the reason.

## Values

`PLATFORM_DOMAIN`: the issuer is `https://auth.${PLATFORM_DOMAIN}/realms/mcp`.

## Secrets (yours)

Secret `keycloak-vault` in namespace `keycloak` (optional): one key per secret the realm refers to
as `${vault.<name>}`, named `mcp_<name>`, such as each company's client secret
(`mcp_<company>`). Keycloak reads them as files.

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

- `local`: an Ingress on k3d's bundled Traefik for `auth.<domain>` (the realms `mcp` and
  `demo-company` and their assets only), serving the certificate `auth-tls`. Workstations trust it
  once they trust the local CA (the certificates module's README).
  - The stand-in company's realm (above).
- `cloud`: not yet. Federation with each company's identity provider (decision 0007) comes with
  a later layer.

## Changes to an existing realm

Keycloak imports `realm.json` only into a realm that does not exist yet, so a change to the file
reaches an installed cluster only through the admin API. Apply each one below that is newer than
your installation, in one pod you signed in to with `kcadm.sh` (Adding a company); replace `<pod>`
with its name.

- **Access tokens carry `groups`.** Run `companies.py --pod <pod> prepare` (Adding a company): it
  adds a missing mapper to the `mcp` scope or corrects the existing OpenID Connect mapper in
  place. A second run leaves correct settings alone. Preparation stops before any writes if
  multiple mappers share the name `company` or `groups`, or if a mapper with either name belongs
  to another protocol. Keycloak preserves the protocol on update.
  Review the conflicting entry and remove or rename it before retrying. The tool does not
  delete a mapper belonging to a different protocol.
- **`admin-cli` takes no password grant.** Keycloak's built-in client allowed it; the platform's
  users sign in only through a browser. This changes only the `mcp` realm's client: `kcadm.sh`
  signs in through the `master` realm and keeps working.

  ```bash
  pod=<pod>
  # MSYS_NO_PATHCONV: Git Bash would rewrite the container paths; elsewhere it changes nothing.
  k() { MSYS_NO_PATHCONV=1 kubectl -n keycloak exec "$pod" -- /opt/keycloak/bin/kcadm.sh "$@" -r mcp --config /tmp/kcadm.config; }
  id=$(k get clients -q clientId=admin-cli --fields id --format csv --noquotes) && [ -n "$id" ] \
    && k update "clients/$id" -s directAccessGrantsEnabled=false -s standardFlowEnabled=false \
         -s implicitFlowEnabled=false -s serviceAccountsEnabled=false \
    && k get "clients/$id" \
         --fields clientId,directAccessGrantsEnabled,standardFlowEnabled,implicitFlowEnabled,serviceAccountsEnabled
  ```

- **Tools marked for approval read `auth_time` (decisions 0021 and 0022).** Run `prepare` again: it adds
  the `auth_time` claim to the `basic` scope. If an existing mapper named `auth_time` uses another
  protocol, preparation stops before any writes. Keycloak preserves the protocol on update.
  Review the conflicting mapper in `basic`, rename it to keep it or remove it if obsolete,
  then run `prepare` again. Then run `link` again for each company, with the
  same arguments as before: it sets the link to pass `max_age` on, and `enable` refuses a link
  that does not. `list` flags each link still without it. For approval, clients should send
  `prompt=login` alone. Verify that the company asks again with the gateway acceptance check.
  Tokens issued before `prepare` carry no `auth_time`. A token refreshed
  after it carries the time of the session's original sign-in.

- **`unknown` is not a company name.** Run `prepare` again
  (`python modules/identity/admin/companies.py --pod <pod> prepare`): it sets the `company`
  attribute's pattern that refuses it for new values. It changes no provider, user or session.

  If a company was linked as `unknown`, move it as a migration (Adding a company): until its
  provider is gone, a sign-in through it still sets `company` to `unknown`, and the provider keeps
  its issuer, so `link` refuses that issuer under another name. `disable --company unknown` (the
  one command that still takes the name); sign its users out (signing out ends their Keycloak
  sessions; an access token already issued still works for the rest of its 5-minute lifetime,
  plus the gateway's allowance for clock skew);
  remove its users, since a first sign-in through the new link is refused while an account with the
  same email exists: their usernames start `unknown.`, but remove only an account whose
  `k get users/<id>/federated-identity` lists `identityProvider` `unknown`, so no local account
  with that prefix goes; remove the provider (`k delete identity-provider/instances/unknown`, with
  `k` as above); then link the company under its new name.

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

[tests/broker.py](tests/broker.py) checks, from outside and without signing anyone in, that a
sign-in to `mcp` with `kc_idp_hint=<company>` is handed to that company:
- it goes through the realm's broker to the authorization endpoint the company's discovery
  document names;
- the request carries the company's client, the broker's redirect URI, PKCE and a state;
- the broker passes on `max_age=0` for existing clients and, in a separate request,
  `prompt=login` without `max_age` for approval;
- the company accepts both requests.

It runs against any linked company; for the stand-in:

```sh
python modules/identity/tests/broker.py --domain <domain> --company demo-company \
  --issuer https://auth.<domain>/realms/demo-company --client-id platform \
  --ca-file platform-ca.crt [--address 127.0.0.1]
```

`--ca-file` adds the local CA to the trusted roots; `--address` connects to that IP for the
platform's own hosts, for a workstation whose DNS does not resolve them.

The gateway module's acceptance check ([../gateway/tests/acceptance.py](../gateway/tests/acceptance.py))
covers this module's side of sign-in: the issuer, PKCE, the redirect rules and closed registration.
