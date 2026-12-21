# Decision records

One file per decision that shapes the platform: the context, the decision, and what follows from
it. A decision is changed by a new record that supersedes the old one, never by editing it.

| # | Decision | Status |
|---|---|---|
| [0001](0001-modules-and-profiles.md) | Everything is a module with a local and a cloud profile | Superseded in part by 0010 |
| [0002](0002-settings-outside-git.md) | A user's settings never enter git | Accepted |
| [0003](0003-one-gateway-streamable-http.md) | One gateway, Streamable HTTP, OAuth 2.1 | Accepted |
| [0004](0004-tokens-checked-locally-exchanged-for-backends.md) | Tokens are checked locally and exchanged for backends | Superseded in part by 0011 and 0023 |
| [0005](0005-tenancy.md) | Companies, departments and teams | Accepted |
| [0006](0006-built-for-thousands-of-users.md) | Built for thousands of users | Superseded in part by 0011 |
| [0007](0007-identity-binds-the-company.md) | The platform's identity provider binds every user to one company | Accepted |
| [0008](0008-state-lives-outside-the-gateway.md) | State lives outside the gateway | Accepted |
| [0009](0009-suspension-offboarding-emergency-access.md) | Suspension, offboarding and emergency access | Accepted |
| [0010](0010-cloud-profile-when-testable.md) | A module gets its cloud profile once it can be tested on a managed cluster | Accepted |
| [0011](0011-signing-keys-refreshed-on-a-timer.md) | The gateway refreshes signing keys on a timer; a new key is published before it signs | Accepted |
| [0012](0012-access-log-in-the-gateway-module.md) | The gateway module owns the access log; the telemetry module replaces it per listener | Accepted |
| [0013](0013-alerting-rules-in-the-metrics-store.md) | The metrics store evaluates the alerting rules; each module ships its own | Accepted |
| [0014](0014-dashboards-signed-in-through-the-identity-module.md) | Operators see dashboards in Grafana, signed in through the identity module | Accepted |
| [0015](0015-gateway-objectives-and-burn-rate-alerts.md) | The gateway has two objectives over 14 days, alerted on by how fast their budgets burn | Accepted |
| [0016](0016-gateway-limits-per-user-and-company-in-each-replica.md) | The gateway limits each user and each company, counted in each replica | Superseded in part by 0017 |
| [0017](0017-one-shared-count-for-every-gateway-replica.md) | One shared count for every gateway replica, and a second replica | Accepted |
| [0018](0018-egress-per-workload.md) | Each workload may reach only what it needs | Superseded in part by 0019 |
| [0019](0019-port-443-outside-the-cluster.md) | Workloads that reach outside the cluster get TCP 443 outside the private ranges only | Accepted |
| [0020](0020-mutual-tls-between-the-gateway-and-its-backends.md) | The gateway and its backends use mutual TLS, with a TLS sidecar per backend and an internal CA | Accepted |
| [0021](0021-tools-marked-for-approval-need-a-fresh-sign-in.md) | Tools marked for approval need a fresh sign-in | Superseded in part by 0022 |
| [0022](0022-request-a-new-login-for-approval.md) | Request a new login for approval | Accepted |
| [0023](0023-group-paths-in-access-tokens.md) | Include a snapshot of group paths in access tokens | Accepted |
| [0024](0024-identity-volume-measurement.md) | Read identity database filesystem space with a separate node collector | Proposed |
| [0025](0025-scheduled-identity-backups.md) | The identity database is backed up daily by a job that restores each dump before it counts | Accepted |
| [0026](0026-tool-access-decided-from-a-synced-directory.md) | Decide each tool request from a synced directory, in one answer for listing and calling | Accepted |
| [0027](0027-audit-record-before-the-call.md) | Save an audit record to disk before a tool call goes on | Accepted |
| [0028](0028-encrypted-backup-copies-outside-the-cluster.md) | Copy the identity backups outside the cluster, encrypted for a key the cluster does not hold | Accepted |
| [0029](0029-audit-copies-outside-the-cluster.md) | Copy the audit records outside the cluster every 15 minutes, checked and encrypted | Accepted |
