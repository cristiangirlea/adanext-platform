# 0014: Operators see dashboards in Grafana, signed in through the identity module

**Status:** Accepted.

## Context

The metrics, log and trace stores hold the platform's data, and operators can reach each store's
API only through `kubectl port-forward`. Operators need dashboards they open in a browser, and
those dashboards show every company's data. So sign-in must be as strong as the platform's own,
and the dashboards must be reviewable like any other change.

## Decision

- **Grafana, in a module of its own (`dashboards`).** It is served at `grafana.<domain>` in the
  same way the identity module serves `auth.<domain>`, with a certificate from the platform issuer.
- **Sign-in only through the identity module's `mcp` realm.**
  - **The client.** Grafana is a confidential client, `grafana`, using the authorization code flow
    with PKCE. Its redirect and sign-out addresses are exact.
  - **Roles.** They are the client's roles, `viewer` and `editor`, carried in the ID token.
    Grafana refuses a user who holds neither (`role_attribute_strict`). No role maps to Grafana's
    Admin: an Admin could create service accounts and tokens that reach the stores without this
    sign-in. Grafana's own settings change through commits, not in the browser.
  - **Operators only.** The ID token also carries the user's `company`, which the identity module
    sets on every sign-in through a company's provider and only administrators can edit. Grafana
    gives a user with a company no role, whatever client roles they hold, so they are refused.
  - **Token checks.** Grafana checks the ID token's signature against the realm's keys.
  - **No local sign-in.** Grafana has no login form, password sign-in or anonymous access.
  - **One local administrator, which no one signs in as.** Grafana refuses any change of a
    user's role that would leave its organization without an administrator. Without one, an
    operator whose client role changed could not sign in again. So Grafana keeps its built-in
    administrator. Its password comes from the Secret, and its login and email are ones no
    operator has: a realm user with the same name is refused, never given that account.
- **An administrator's tool creates the client** (`modules/dashboards/admin/client.py`). The
  identity module imports `realm.json` only into a realm that does not exist yet, so a client added
  there would never reach an installed cluster. The tool works through `kcadm.sh`, like the
  identity module's company tool.
  - It creates or updates the client, its roles and its role mapper.
  - It sets the client's secret from the Secret `grafana` the user creates. The secret travels on
    stdin and is never printed.
  - The client asks for no client scope but `basic`, and carries its own claims (username, email,
    name and its roles) in the ID token and user info only. The realm's `mcp` scope, with the
    gateway's audience, never reaches Grafana's tokens.
  - It changes nothing that already matches, so it is safe to run again.
- **Server-to-server calls stay in the cluster.** Grafana exchanges the code, reads the keys and
  reads user info on Keycloak's Service, so the identity module's network policy admits Grafana as
  it admits the gateway. Browsers use the public sign-in address.
- **Data sources are the three stores' query addresses**, provisioned from files. Each store's
  network policy admits Grafana on that port only.
- **Dashboards are code.**
  - They are JSON files in a ConfigMap that Grafana loads from files. Edits in the browser are not
    saved, so a change is a reviewed commit.
  - The dashboards module ships the platform's own dashboards (the gateway's use, and the
    platform's health), since it needs the modules whose metrics they read. The telemetry module
    cannot ship them: its ConfigMap would have to live in the `dashboards` namespace, so telemetry
    would need `dashboards`, which needs telemetry, and telemetry could no longer be installed
    without Grafana.
  - A later module that needs `dashboards` adds a ConfigMap `dashboards-<module>` in the
    `dashboards` namespace, as modules add rules to the metrics namespace (decision 0013). Grafana
    mounts each such ConfigMap as an optional volume in a folder of its own, so two modules'
    files never meet.
  - The files are the only source: a dashboard whose file is removed is removed from Grafana.
  - Each query names only series the metrics store receives, checked by the same test as the
    alerting rules.
- **One replica, its state on a volume.** Users, preferences and sessions are Grafana's only state;
  the dashboards and data sources come from files. Running more than one replica needs a shared
  database, which comes with the high-availability layer.
- **Operators only.** The stores hold every company's data. Views per company wait for isolation
  per company in the stores.

## Consequences

- A network policy admits a port, not a path, and any signed-in user can send a request through a
  data source to any path on its port. So each data source's port serves reading only:
  - The log store gets a query port (3102): a proxy in its pod that passes Loki's read API, GET
    (and HEAD) only. Loki's own port also flushes and stops the store, and Grafana does not filter
    it. Live tailing is not passed.
  - On the metrics store's port (9090), which also takes writes, Grafana itself refuses every
    write and administration path through a data source.
  - The trace store's query port (3200) serves its query API and read-only status pages; spans
    arrive on another port.
- Keycloak's Service also serves its admin API, so Grafana's pod can reach that API on Keycloak's
  port. Every admin call still needs an administrator's token.
- An operator needs a role on the `grafana` client before their first sign-in. The module's
  README shows how to grant one.
- Changing a dashboard means a commit and a new version of the module. That is the price of
  reviewing it.
