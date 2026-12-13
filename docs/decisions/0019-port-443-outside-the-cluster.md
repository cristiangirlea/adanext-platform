# 0019: Workloads that reach outside the cluster get TCP 443 outside the private ranges only

**Status:** Accepted. Supersedes in part [0018](0018-egress-per-workload.md): a destination is
named by address for these three workloads, TCP 443 outside the private ranges.

## Context

Decision 0018 gave each workload a list of what it reaches. It left out the workloads whose
destinations are outside the cluster, because a network policy cannot name them by selector:

- **Keycloak** calls each company's OpenID Connect provider (its discovery document, token, key and
  userinfo endpoints). The providers are the companies' own and can be anywhere.
- **Alertmanager** sends notifications to the webhook addresses in the user's Secret
  `alertmanager-receiver`.
- **The MCP test server** installs its packages from the npm registry when its pod starts.

The gateway also reaches outside addresses, the servers it routes to; the planned server catalog
will list them, and its limits get a decision of their own.

A policy can name an outside destination only by its IP addresses, and a provider's or a
receiver's addresses are not known in advance and change. It cannot name a host, so an allowed
range is all of the internet or nothing.

The danger in allowing "the internet" is everything that is not the internet but is reachable by
address: the nodes, other pods and Services, the network the cluster runs in, and a cloud's
metadata endpoint, which hands out the node's credentials. On k3d and on most clusters these sit in
the private, shared and link-local ranges.

## Decision

- **These three workloads may reach TCP 443 on any address except the private and special
  ranges:**
  - IPv4: 10.0.0.0/8, 172.16.0.0/12 and 192.168.0.0/16 (private), 100.64.0.0/10 (shared, used by
    some clusters for pods), 127.0.0.0/8 (loopback) and 169.254.0.0/16 (link-local, where the cloud
    metadata endpoints are);
  - IPv6: fc00::/7 (unique local), fe80::/10 (link-local) and ::1/128 (loopback). The unique
    local range is written as fc00::/8, fd00::/9 and fd80::/9: k3s's policy controller turns
    `::/0` into 2000::/3 and fd00::/8, and an address matches its most specific entry first, so a
    single fc00::/7 exception would not hold against fd00::/8. What k3s then allows over IPv6 is
    2000::/3, the global unicast range. An IPv4-mapped range
    (::ffff:0:0/96) cannot be written: Kubernetes refuses an exception it does not see inside
    `::/0`, and a connection to such an address leaves as IPv4, where the IPv4 exceptions apply.

  The rule is the same in all three. A test pins its ranges and port, checks that each exception
  is a valid range strictly inside its block, and that no other workload has an address rule. It
  filters destination addresses and a port; it does not see names or what is sent over the port.
- **Port 443 only.** Every provider and receiver the platform documents is an `https://` address
  on the default port. The policy cannot check that what goes over the port is HTTPS; the
  workloads' configurations use `https://` addresses. A destination on another port needs a
  profile change, not a wider default.
- **Everything else stays named by selector.** Keycloak also reaches the cluster's DNS, its
  replicas (8080, 7800, 57800) and its database's instances (5432). Alertmanager and the test
  server reach only DNS besides the outside rule.

## Consequences

- A company provider, receiver or registry mirror on a private network (a provider inside a
  company's network reached over a VPN), or on a port other than 443, is refused. The user adds its
  range and port in their own profile: a patch that appends an egress rule to that workload's
  policy. A destination inside the cluster (a webhook adapter, a registry mirror) is named by a
  namespace and pod selector instead, and its own policy must admit the caller.
- A pod or node address outside the excluded ranges (a cluster whose network uses public
  addresses) is covered by the rule; such a cluster's profile adds its ranges to the exceptions.
- The rule allows connections to any public address on 443. A workload that was taken over can
  still send data to a server of the attacker's on 443; this decision narrows what it can reach
  inside, not outside. Limiting by name needs a proxy that reads the destination's name, which is
  not part of the platform.
- A policy applies to a whole pod: the test server's process may reach the registry too, though
  only its install step needs it.
- Some clouds serve host services from public addresses (a cloud's DNS or wire server, for
  example). A cloud profile must add those to the exceptions when it is tested.
- A cluster that reaches IPv4 through NAT64 with a prefix of its own network can reach a private
  IPv4 address that way; such a cluster's profile adds that prefix to the exceptions. The
  well-known prefix 64:ff9b::/96 does not carry private IPv4 addresses.
- On k3d, whose network is IPv4 only, the IPv6 rule has no effect; the network's policy controller
  applies each address family on its own.
