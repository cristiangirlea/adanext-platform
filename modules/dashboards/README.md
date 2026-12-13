# dashboards

Grafana for the platform's operators, at `https://grafana.<domain>`. Its dashboards show the
gateway's use per company and the platform's health. Its data sources reach the metrics, log and
trace stores, for exploring. Users sign in only through the identity module's `mcp` realm, and only
users who hold a role on the client `grafana` get in
([decision 0014](../../docs/decisions/0014-dashboards-signed-in-through-the-identity-module.md)).

The stores hold every company's data, so this module is for the platform's operators only. Views
per company wait for isolation per company in the stores.

## What it installs

- Namespace `dashboards`.
- StatefulSet `grafana` (Grafana 13.4.0, one replica) with a 1 GiB volume for its users,
  preferences and sessions. It runs as a non-root user with a read-only root filesystem and no
  service account token. It makes no calls outside the platform: no usage reports, update checks,
  news or plugin downloads.
- Sign-in:
  - Only through the `mcp` realm, as the confidential client `grafana`, with the authorization code
    and PKCE.
  - Grafana exchanges the code, checks the ID token's signature and reads user info on Keycloak's
    Service, inside the cluster.
  - The client's roles map to Grafana's: `viewer` to Viewer, `editor` to Editor (who can also
    explore the stores' data). A user who holds neither is refused. No role maps to Grafana's
    Admin, who could create service accounts and tokens that skip this sign-in.
  - A company's user (one with a `company`, set on every sign-in through a company's provider) is
    refused whatever roles they hold: the stores hold every company's data.
  - Grafana has no login form, password sign-in or anonymous access.
  - It keeps one local administrator, `local-admin`, which no one can sign in as. Grafana refuses
    any role change that would leave its organization without an administrator, so without it an
    operator whose role changed could not sign in again.
  - Signing out also ends the session in Keycloak.
- Data sources, from `base/datasources.yaml`: `Metrics` (the metrics store, port 9090), `Logs` (the
  log store's query port, 3102, which serves its read API only, so Explore cannot tail logs live) and `Traces` (the trace store's query API, 3200). A data source dropped from the
  file is removed from Grafana; none can be edited in the browser.
- Dashboards, from the ConfigMap `dashboards-platform` (`base/dashboards/`), in the folder Platform.
  The files are the only source: a change made in the browser is not saved, and a dashboard whose
  file is removed is removed. A dashboard changes through a commit.
  - **Gateway:** calls per second, server errors and refused calls, and call duration, per company
    and in total; and per backend, for the chosen companies: calls per second, the share that
    failed (as the backend alerts count it), and the 95th-percentile duration, GET streams aside;
    and the calls the gateway's rate limits refused, per company.
  - **Platform health:** each component's health job; the collector's refused and failed data and
    its queues; the metrics store's size and failures; the log store's intake, discards, disk and
    retention; the trace store's intake, discards, volume, blocks, flushes and retention; Keycloak's
    requests by status, database connections and ready replicas; the identity database's roles,
    replication and volume (an estimate); the gateway's availability and latency against their
    objectives, and the share of each 14-day error budget left. Each panel
    behind an alert says which alert (the telemetry module's README lists them).
- Service `grafana` (3000), the Ingress (local profile) and the certificate `grafana-tls` from the
  platform issuer.
- NetworkPolicies:
  - Only the ingress controller reaches Grafana.
  - Grafana reaches the cluster's DNS, each store on its query port only, and Keycloak on its HTTP
    port, and nothing else (decision 0018). The stores' and the identity module's policies admit
    it on those ports.
  - Grafana does not fetch plugin signing keys from outside; it uses the ones built in. Importing a
    dashboard by its grafana.com number or address does not work: paste its JSON instead.

Alerts are the alerts module's; Grafana's own alerting is off.

## Needs and provides

Needs `identity`, `certificates`, `metrics`, `logs`, `traces` and `telemetry` (whose metrics the
dashboards read). Provides `dashboards`.

## Values

- `PLATFORM_DOMAIN`: Grafana is served at `grafana.<domain>`, and sends browsers to `auth.<domain>`
  to sign in.

## Secrets (yours)

Secret `grafana` in namespace `dashboards`, created before the module, with three keys:

- `client-secret`: the client's secret in Keycloak, at least 32 characters, each a letter, a digit
  or one of `. _ ~ + / = -` (the recipe below makes 64 hex digits). The client tool copies it into
  Keycloak.
- `secret-key`: Grafana's key for what it encrypts in its database. Keep it: a new key makes what
  Grafana stored with the old one unreadable.
- `admin-password`: the local administrator's password. No sign-in accepts it; it is set so that
  the account never has a known one.

Grafana reads them as files, never from its environment. Keep the Secret SOPS-encrypted in your
own repository, or create it by hand from files only you can read, so that no value appears on a
command line:

```bash
kubectl create namespace dashboards
# Run it in bash. In a subshell, so that a failed step stops it, and removes the files, without closing yours.
(
  set -euo pipefail
  umask 077
  dir="$(mktemp -d)"
  trap 'rm -f -- "$dir/client-secret" "$dir/secret-key" "$dir/admin-password"; rmdir -- "$dir"' EXIT
  for key in client-secret secret-key admin-password; do
    openssl rand -hex 32 | tr -d '\r\n' > "$dir/$key"
    test "$(wc -c < "$dir/$key")" -eq 64
  done
  kubectl -n dashboards create secret generic grafana --from-file="$dir/client-secret" \
    --from-file="$dir/secret-key" --from-file="$dir/admin-password"
)
```

## Installing

1. Create the Secret above, then enable the module.
2. Create the client in Keycloak. The identity module imports its realm only once, so a module
   added later brings its client with this tool. Sign in to a Keycloak pod with `kcadm.sh` as the
   identity module's README shows (Administration), then:

   ```sh
   python modules/dashboards/admin/client.py --pod <pod> apply
   ```

   It creates or updates the client `grafana`, its roles and its claims, and copies the client
   secret from the Secret `grafana` through kcadm.sh's stdin; it never prints it, and removes it from
   any error it shows. `check` instead of `apply` only reads, and exits 1 when anything differs.

   To change the client secret: change it in the Secret, run `apply` again, then restart Grafana,
   which reads its files when it starts (`kubectl -n dashboards rollout restart statefulset
   grafana`). Until the restart, sign-ins fail.
3. Give each operator a role on the client. An operator is a user of the `mcp` realm:

   ```bash
   pod=<pod>
   # MSYS_NO_PATHCONV: Git Bash would rewrite the container paths; elsewhere it changes nothing.
   MSYS_NO_PATHCONV=1 kubectl -n keycloak exec "$pod" -- /opt/keycloak/bin/kcadm.sh add-roles \
     -r mcp --uusername <operator> --cclientid grafana --rolename viewer --config /tmp/kcadm.config
   ```

   Use `editor` for operators who explore the stores' data. No role makes an operator Grafana's
   administrator, who could create service accounts and tokens that skip this sign-in. A role
   change applies at the operator's next sign-in. Grafana refuses a user who has a `company` (a
   company's user, signed in through its own provider), whatever roles they hold, and a user whose
   username is `local-admin`, its administrator's login.

## Adding dashboards from another module

A module that needs `dashboards` ships its dashboards as JSON files in a ConfigMap
`dashboards-<module>` in namespace `dashboards`. `base/grafana.yaml` mounts it as an optional volume
at `/etc/grafana/dashboards/<module>`, so two modules' files never meet; Grafana loads every folder
under `/etc/grafana/dashboards`. Its queries name only series the metrics store receives, and never
write `${` (`docs/modules.md`).

## Profiles

- `local`: an Ingress on k3d's bundled Traefik for `grafana.<domain>`, serving the certificate
  `grafana-tls`.
- `cloud`: not yet (decision 0010).

## Tests

- `tests/dashboards_test.py` checks the rendered module, offline:
  - the pinned image and the pod's lockdown, with secrets read as files;
  - each sign-in and security setting;
  - that the data sources point at the stores' own Services and ports, and that each store's
    policy admits Grafana there only;
  - that the dashboards are all provisioned, and every query names only series the metrics store
    receives.
- `tests/dashboards_client_test.py` runs the client tool against a fake Keycloak.
- `tests/dashboards_acceptance_test.py` runs the acceptance check against a fake Grafana.

On a cluster, after the steps above, sign in as an operator in a browser and copy the cookie
`grafana_session`. Then:

```sh
GRAFANA_SESSION=<cookie> CA_FILE=<the local CA> \
GRAFANA_ADMIN_PASSWORD="$(kubectl -n dashboards get secret grafana -o jsonpath='{.data.admin-password}' | base64 -d)" \
python modules/dashboards/tests/acceptance.py
```

Signed out, it checks that every page sends the browser to the `mcp` realm, with PKCE and
Grafana's exact redirect address. It also checks that anonymous calls and the image's default
administrator are refused, and with `GRAFANA_ADMIN_PASSWORD` that the local administrator's real
password gets no session either, over basic auth or the login endpoint. It never prints the
password or the cookie. With the session, it checks each data source and each
dashboard through Grafana, and that the log store answers Grafana only on its read-only query port. Without one, `--signed-out-only` runs only the first part, and says so.
