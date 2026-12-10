"""The identity module's acceptance check, against a running cluster, read-only (kubectl get and
kubectl logs; it changes nothing):

- the database Cluster has both instances ready and a primary;
- both Keycloak replicas are ready (with metrics on, readiness includes the database pool, so a
  ready replica reaches PostgreSQL);
- each replica's latest cache view holds exactly the ready replicas, so they share sessions and
  caches instead of running as two separate servers. The view is read from the replica's log: a
  replica whose view line has rotated out of its log fails the check (it cannot be verified),
  never passes it.

Usage: python modules/identity/tests/acceptance.py [--context NAME] [--namespace keycloak]
Exit 0 when every check passes, 1 otherwise.
"""
import argparse
import json
import re
import subprocess
import sys

REPLICAS = 2
INSTANCES = 2
# Logged by every replica each time the cache cluster's membership changes; the last one is current.
VIEW = re.compile(r"ISPN000094: Received new cluster view for channel \S+: \[[^\]]*\] \((\d+)\) \[([^\]]*)\]")


class Failed(Exception):
    pass


def kubectl(context):
    def run(args):
        cmd = ["kubectl"] + (["--context", context] if context else []) + args
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failed(f"kubectl {' '.join(args)}: {e}")
        if r.returncode != 0:
            raise Failed(f"kubectl {' '.join(args)}: {r.stderr.strip()}")
        return r.stdout
    return run


def ready(pod):
    if pod.get("metadata", {}).get("deletionTimestamp"):
        return False
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in pod.get("status", {}).get("conditions", []))


def pod_of(member, names):
    """The ready pod a cache member is: its node name is the pod's host name plus a suffix."""
    for name in names:
        if member == name or member.startswith(name + "-"):
            return name
    return None


def check(run, namespace="keycloak"):
    """Each check as (name, passed, detail). `run(args)` returns kubectl's output or raises Failed."""
    results = []
    status = json.loads(run(["-n", namespace, "get", "clusters.postgresql.cnpg.io", "keycloak-db",
                             "-o", "json"])).get("status", {})
    instances = status.get("readyInstances", 0)
    primary = status.get("currentPrimary")
    results.append(("database instances ready", instances == INSTANCES and bool(primary),
                     f"{instances} of {INSTANCES} ready, primary {primary or 'none'}"))

    pods = json.loads(run(["-n", namespace, "get", "pods", "-l", "app=keycloak", "-o", "json"]))
    names = sorted(p["metadata"]["name"] for p in pods.get("items", []) if ready(p))
    results.append(("keycloak replicas ready", len(names) == REPLICAS,
                    f"{len(names)} of {REPLICAS} ready: {', '.join(names) or 'none'}"))

    for name in names:
        views = VIEW.findall(run(["-n", namespace, "logs", name, "-c", "keycloak"]))
        if not views:
            results.append((f"{name} cache view", False, "no cache view in its log"))
            continue
        _, members = views[-1]
        seen = sorted(pod_of(m.strip(), names) or f"{m.strip()} (not a ready replica)"
                      for m in members.split(","))
        results.append((f"{name} cache view", seen == names, f"members: {', '.join(seen)}"))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--context", help="kubectl context (default: the current one)")
    parser.add_argument("--namespace", default="keycloak")
    args = parser.parse_args(argv)
    try:
        results = check(kubectl(args.context), args.namespace)
    except (Failed, ValueError, KeyError) as e:
        print(f"FAIL {e}")
        return 1
    for name, passed, detail in results:
        print(f"{'ok  ' if passed else 'FAIL'} {name}: {detail}")
    return 0 if results and all(passed for _, passed, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
