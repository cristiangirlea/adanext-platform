# 0024: Measure the filesystem under each identity database claim

**Status:** Proposed for the local profile.

## Context

Database sizes and the write-ahead log omit other files and filesystem overhead. The
database operator has no free-space gauge. Mounting the same data in another workload
would give that workload access to the database files.

## Decision

Use a separate instance of the pinned collector on each eligible Linux node. It reads
only the local kubelet's metrics endpoint and sends just the two filesystem gauges for
the database claims to the metrics store. The main collector keeps its DNS discovery
and no API token. The reader needs no host mounts, host networking, node discovery,
node proxy or access to the data volumes. Give it only `get` on `nodes/metrics`.

The local profile asks the local-path provisioner for Local volumes on new claims.
Keep the database and log size estimate on the dashboard for comparison. Alert on
available space and warn separately when either measurement is missing.

## Consequences

The service account can read metrics for all nodes. Filtering limits export only.
On k3d, the base egress policy alone can block the local kubelet. The operator renders
a separate egress policy for TCP 10250 to individual approved private node addresses.
All readers can reach those addresses, although each scrapes only its own node. Refresh
that policy when the nodes change. The reader needs a kubelet
certificate trusted by the mounted CA for that node IP and a driver that reports both
gauges. Existing hostPath volumes need migration. A shared filesystem reports the
node's remaining space regardless of the claim size. A managed profile needs its own
review of serving certificates, permissions and volume statistics.
