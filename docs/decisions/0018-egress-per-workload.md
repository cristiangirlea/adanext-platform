# 0018: Each workload may reach only what it needs

**Status:** Accepted; superseded in part by [0019](0019-port-443-outside-the-cluster.md).

## Context

Every module has a network policy that says who may reach its pods. None of them said what the
pods may reach, so any pod could open connections to any other pod in the cluster and to the
internet. A store, a dashboard or a test server that was taken over could read other services,
probe the cluster, or send data out.

The platform's workloads fall into groups by what they connect to:

- **Inside the cluster only, and not to the Kubernetes API:** the metrics, log and trace stores,
  Grafana, the rate-limit service and its store. Their configurations name every destination.
- **The Kubernetes API:** the operators (cert-manager, the PostgreSQL operator, the gateway's
  controller), the database instances, and the telemetry collector, which finds the gateway's pods
  through the API. A policy can name the API server only by its address, which differs per
  cluster.
- **Addresses outside the cluster:** Keycloak (each company's identity provider), Alertmanager (its
  receivers), the gateway (the servers it routes to, which the planned server catalog will list),
  and the MCP test server, which installs its packages from the registry when it starts.

Checked on the pinned images before this was written: Loki and Tempo run with no network at all
(`docker run --network none`) and become ready; Loki stores and serves a log line; Tempo's parts
talk over the pod's loopback.

## Decision

- **Each workload's network policy also lists what it reaches, and refuses the rest**
  (`policyTypes: [Ingress, Egress]`). A destination is named by namespace and pod labels, with
  its ports, never by address or as "anywhere".
- **DNS is a destination like any other:** the cluster's DNS pods (`k8s-app: kube-dns` in
  `kube-system`) on port 53, for the workloads that resolve names. A workload that resolves nothing
  gets no DNS.
- **Both sides are written down and tested together.** A rule that lets a workload reach another
  is matched by the destination's own ingress rule; `tests/network_egress_test.py` checks, on the
  rendered modules, that each workload reaches exactly the destinations its table lists, that
  each destination exists and listens on that port, and that it admits the caller.
- **This decision applies first to the first group.** The second group needs the API server's
  address as a setting, and the third needs a decision on how outside addresses are named; each
  comes in a slice of its own, as does mutual TLS between the gateway and its backends.

## Consequences

- A new connection between modules needs both policies changed, or the test fails before a
  cluster does.
- A new connection to anything not listed is refused, and the workload's log says so. Grafana's
  plugin-key fetch from outside is turned off for this reason, and importing a dashboard by its
  grafana.com number or address does not work.
- The policies limit connections, not names: the cluster's DNS still forwards questions about
  outside names, so a workload with DNS can learn an outside address, though it cannot connect to
  it, and could carry data out in the names it asks about. Only the workloads that resolve names
  get DNS.
- On an existing install, a connection opened before the policy was applied may stay open until it
  closes; restarting the module's pods ends them.
- Policies are enforced only on a cluster whose network enforces them, egress included. k3d's
  network does; a managed cluster's must be checked with its cloud profile.
- On a cluster whose DNS runs elsewhere (a node-local cache, for example), the DNS rule must
  change with that cluster's profile.
