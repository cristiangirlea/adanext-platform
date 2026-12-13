# 0013: The metrics store evaluates the alerting rules; each module ships its own

**Status:** Accepted.

## Context

The metrics store holds the gateway's metrics and the observability components' health. Alerts
need rules evaluated over those series, a component that groups the alerts and sends them, and a
way for each module to add rules for what it runs, without one module editing another's files.
The platform must also notice when its own alert path is down: a metrics store that is not
running evaluates no rule.

## Decision

- **Rules run in the metrics store.** It already holds every series the rules read, so no other
  component queries it. It loads every file in `/etc/prometheus-rules/` and reloads them when
  they change (`--config.auto-reload`), without a restart.
- **A module adds rules with one ConfigMap**, `rules-<module>`, in the `metrics` namespace, holding
  one file `<module>.yml`, generated without a hash suffix so its name stays fixed. The metrics
  module's StatefulSet projects each such ConfigMap into that folder as an optional source: a
  module that is not installed adds nothing and stops nothing. Adding a module with rules adds its
  name to that list in the same change; a test fails until it is there, and a listed name that no
  module renders fails too.
- **A module's rules name only series the store receives**: the health jobs' listed families,
  `up`, and the gateway's metrics. A unit test reads every rule and fails on any other name. Each
  rule has a `severity` (`critical`, `warning` or `none`), a summary and a description, and a
  promtool unit test (`tests/rules-test.yml`) in which it fires; `make rules` runs them with the
  metrics store's pinned promtool.
- **Alertmanager is its own module, `alerts`.** The metrics store finds it by its Service's name,
  like the health jobs find the stores: no role, and no target while it is not installed. It sends
  to webhook addresses it reads from the Secret `alertmanager-receiver`, which the user creates;
  nothing about the receiver is in git.
- **A Watchdog alert is always firing** (the `alerts` module's rule) and goes to a second address
  every 5 minutes. A service outside the platform watches that address and alerts when the
  notifications stop: that covers a stopped metrics store, rules that no longer load, a stopped
  Alertmanager and a cluster that is down, none of which can report itself.

## Consequences

- Rules are evaluated once a minute against at most the store's retention; nothing evaluates them
  while the metrics store is down, which the Watchdog covers.
- The metrics module names every module that has rules. That list is short and changes when a
  module gains rules, which is reviewed with the rules themselves.
- Rule files are JSON, which the store reads as YAML, so the unit tests read them with the standard
  library.
- The Watchdog proves the path to the watchdog address only. Delivery to the main address is
  checked by the alerts module's acceptance check, which sends a test alert to a receiver of its
  own at that address and reads Alertmanager's count of that receiver's requests, sent and failed.
- A stopped collector is reported through this path (its series stop, and an absence rule
  fires); only the metrics store and Alertmanager need the outside watcher.
