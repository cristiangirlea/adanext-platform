# alerts

Alertmanager (`v0.35.1`, pinned by digest) in namespace `alerts`. It takes the alerts the
[metrics](../metrics/) store raises from every module's rules, groups them and sends them to a
webhook address you choose. It also adds the Watchdog: an alert that is always firing, sent every
5 minutes to a second address that a service outside the platform watches. When the Watchdog
stops arriving, the metrics store, its rules, this Alertmanager or the whole cluster is down,
which none of them can report themselves
([decision 0013](../../docs/decisions/0013-alerting-rules-in-the-metrics-store.md)).

## What it installs

- StatefulSet `alertmanager` with one replica and a 1 Gi volume for silences and the notification
  log, kept for 5 days.
  - Every alert goes to receiver `platform`, grouped by `alertname` and `job`: the first
    notification 30 seconds after a group starts, new alerts in it every 5 minutes, a reminder
    every 4 hours, and a notice when it resolves. The Watchdog goes to receiver `watchdog` every
    5 minutes instead, and the acceptance check's test alert to receiver `acceptance`, at the
    same address as `platform` but counted apart.
  - It counts notifications per receiver (`--enable-feature=receiver-name-in-metrics`).
  - Both are webhooks: Alertmanager posts its JSON payload to the address. It reads each address
    from the Secret below whenever it sends, so changing the Secret needs no restart.
  - It runs as a non-root user with a read-only root filesystem and no capabilities, with requests
    and a memory limit, without a service account token, and with no peers (one replica).
- Service `alertmanager` (port 9093), inside the cluster only. The metrics store finds it by this
  name.
- NetworkPolicy `alertmanager`: only the metrics store reaches it. It reaches only the cluster's
  DNS and, for the receivers, TCP 443 on addresses outside the private, shared, loopback and link-local ranges; any other connection it opens is refused
  (decision 0019). The policy filters addresses and the port, not the protocol: give `url` and
  `watchdog-url` as `https://` addresses on the default port. A receiver on a private network or
  another port needs an egress rule added in your profile.
- ConfigMap `rules-alerts` in namespace `metrics`: the Watchdog rule, which the metrics store loads.

The rules for the gateway and the observability components are the [telemetry](../telemetry/)
module's; that README lists them.

## Values

None.

## Secrets

Create the Secret `alertmanager-receiver` in namespace `alerts` before installing the module; the
pod does not start without it:

```bash
kubectl create namespace alerts
kubectl -n alerts create secret generic alertmanager-receiver \
  --from-literal=url=https://alerts.example.invalid/hook \
  --from-literal=watchdog-url=https://heartbeat.example.invalid/ping
```

- `url`: where every alert goes, as Alertmanager's webhook JSON. A chat or paging service that
  does not take that format directly needs an adapter in front of it.
- `watchdog-url`: a service outside the platform that expects a request at least every 5 minutes
  and alerts you, by another path, when one does not come (give it 10 minutes or more of grace).
  Pointing it at `url` only works if you watch for the Watchdog's absence yourself.

Treat both as secrets: an address often holds a token. They never go in git or in the settings.

## Profiles

- `local`: as in `base`.
- `cloud`: not yet; it comes with the cloud layer.

## Tests

`make render` builds it, and `make rules` runs `tests/rules-test.yml`, in which the Watchdog fires
with no input. `tests/alerts_test.py` checks that:
- each module's rules reach the metrics store under the name it loads, and the store finds this
  Alertmanager by its Service;
- only the metrics store reaches Alertmanager, and Alertmanager reaches only DNS and TCP 443 outside
  the private and special ranges (the whole policy is compared; `tests/network_egress_test.py` checks the same rule
  across modules);
- the configuration names no address: both come from the Secret's files, which are not optional,
  and the Watchdog and the test alert have their own routes;
- the image is pinned and runs without privileges.

It was checked outside a cluster with the pinned images: the metrics store with the metrics
module's configuration and both modules' rules sent the Watchdog through Alertmanager with this
configuration to a test receiver's watchdog address. The acceptance check passed against it, and
failed when the `url` file pointed at an address that answered 500, when a silence covered its
test alert, and when started while an earlier run's test alert was in flight. A changed rule file
was loaded within a minute, with no restart.

### Acceptance check

Against a cluster with the metrics and alerts modules, a few minutes after both start, with a
`url` Alertmanager may reach (an `https://` address on the default port, outside the private and
special ranges):

```bash
kubectl -n alerts port-forward statefulset/alertmanager 9093:9093 &
python modules/alerts/tests/acceptance.py --alertmanager http://127.0.0.1:9093
```

It fails unless the Watchdog is active (the metrics store loads the rules and reaches
Alertmanager), and unless a test alert it sends (`AlertPathTest`, severity `none`, in a group of its
own) is neither silenced nor inhibited and is sent to receiver `acceptance`, at your `url`, with at
least one request and no failed one. Only one test alert is in flight at a time, so those counts
are this run's: the check refuses to start while an earlier test alert is there, and fails when
another run's appears during it. A test alert stays for 4 minutes, longer than any run's wait (15
to 120 seconds, `--wait`) plus its route's retries, so start a new run after that. Your receiver gets the test
alert once, with no resolution. `tests/alerts_acceptance_test.py` runs the check against a fake
Alertmanager.
