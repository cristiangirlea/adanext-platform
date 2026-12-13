"""Check or rebuild the identity database's replica. A replica that fell more than
max_slot_wal_keep_size behind loses its replication slot and can never stream again; the only way
back is a new replica copied from the primary. A platform administrator runs it with kubectl.

  check     read-only: the current and target primary, each instance's role, whether the replica
            is in recovery and streams, and any fence on the cluster.
  rebuild   delete the replica's volume claim and pod, so the operator creates a new replica from
            the primary. It refuses unless REPLICA is the cluster's one replica, neither its
            current nor its target primary, not streaming, and the cluster has no fence. It then
            fences REPLICA (the operator stops its PostgreSQL, so it cannot be promoted), waits
            until its PostgreSQL has stopped, checks the primaries again, deletes, and always lifts
            the fence it set, and only that one.

Usage:
  python modules/identity/admin/replica.py [--context NAME] check
  python modules/identity/admin/replica.py [--context NAME] rebuild --replica REPLICA
"""
import argparse
import json
import subprocess
import sys
import time

NAMESPACE = "keycloak"
CLUSTER = "keycloak-db"
FENCE = "cnpg.io/fencedInstances"
ROLE = "cnpg.io/instanceRole"
PGDATA = "/var/lib/postgresql/data/pgdata"
STREAMING = ("SELECT pg_catalog.pg_is_in_recovery(), (SELECT pg_catalog.count(*) FROM "
             "pg_catalog.pg_stat_wal_receiver WHERE status OPERATOR(pg_catalog.=) 'streaming')")
# pg_ctl status: 0 while PostgreSQL runs, 3 once it has stopped.
STOPPED = 3


class Failed(Exception):
    pass


def kubectl(context):
    """run(args, check=True) -> the finished kubectl call in the identity namespace."""
    base = ["kubectl"] + (["--context", context] if context else []) + ["-n", NAMESPACE]

    def run(args, check=True):
        try:
            r = subprocess.run(base + args, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failed(f"kubectl {' '.join(args)}: {e}")
        if check and r.returncode != 0:
            raise Failed(f"kubectl {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
        return r
    return run


def read_json(run, args):
    out = run(args + ["-o", "json"]).stdout
    try:
        return json.loads(out)
    except ValueError:
        raise Failed(f"kubectl {' '.join(args)}: not JSON")


def state(run):
    """The cluster's primaries and fence, and its instances' roles."""
    cluster = read_json(run, ["get", "cluster", CLUSTER])
    pods = read_json(run, ["get", "pods", "-l", f"cnpg.io/cluster={CLUSTER},cnpg.io/podRole=instance"])
    status = cluster.get("status") or {}
    return {
        "primary": status.get("currentPrimary") or "",
        "target": status.get("targetPrimary") or "",
        "fence": ((cluster.get("metadata") or {}).get("annotations") or {}).get(FENCE, ""),
        "roles": {p["metadata"]["name"]: (p["metadata"].get("labels") or {}).get(ROLE, "")
                  for p in pods.get("items", [])},
    }


def streaming(run, pod):
    """(in recovery, streaming receivers) from the pod's PostgreSQL, or None when it does not answer."""
    r = run(["exec", pod, "-c", "postgres", "--", "psql", "-Atc", STREAMING], check=False)
    parts = r.stdout.strip().split("|") if r.returncode == 0 else []
    if len(parts) != 2 or parts[0] not in ("t", "f") or not parts[1].isdigit():
        return None
    return parts[0] == "t", int(parts[1])


def fenced(value):
    return value not in ("", "[]")


def check(run, out):
    s = state(run)
    out(f"primary: {s['primary'] or 'none'} (target {s['target'] or 'none'})")
    for pod, role in sorted(s["roles"].items()):
        answer = streaming(run, pod)
        how = ("PostgreSQL does not answer" if answer is None else
               f"in recovery {'yes' if answer[0] else 'no'}, streaming receivers {answer[1]}")
        out(f"{pod}: {role or 'no role'}; {how}")
    out(f"fence: {s['fence'] if fenced(s['fence']) else 'none'}")


def not_primary(s, replica):
    if not s["primary"] or not s["target"]:
        raise Failed(f"the cluster names no current or target primary (current '{s['primary']}', "
                     f"target '{s['target']}'): nothing deleted")
    if replica in (s["primary"], s["target"]):
        raise Failed(f"{replica} is the current or target primary: nothing deleted")
    if s["roles"].get(replica) != "replica":
        raise Failed(f"{replica} is not labelled a replica ({s['roles'].get(replica) or 'no role'}): nothing deleted")


def rebuild(run, out, replica, sleep=time.sleep, wait=300, every=5):
    s = state(run)
    if fenced(s["fence"]):
        raise Failed(f"the cluster already has a fence ({s['fence']}): lift it or finish that work first")
    replicas = sorted(p for p, role in s["roles"].items() if role == "replica")
    if replicas != [replica]:
        raise Failed(f"{replica} is not the cluster's one replica (replicas: {', '.join(replicas) or 'none'})")
    not_primary(s, replica)
    answer = streaming(run, replica)
    if answer is not None and (not answer[0] or answer[1] > 0):
        raise Failed(f"{replica} {'is not in recovery' if not answer[0] else 'streams from the primary'}: "
                     "it needs no rebuild")
    ours = json.dumps([replica])
    # No --overwrite: a fence set since the check above makes this fail.
    run(["annotate", "cluster", CLUSTER, f"{FENCE}={ours}"])
    out(f"fenced {replica}; waiting for its PostgreSQL to stop")
    problem = None
    try:
        waited = 0
        while run(["exec", replica, "-c", "postgres", "--", "pg_ctl", "status", "-D", PGDATA],
                  check=False).returncode != STOPPED:
            if waited >= wait:
                raise Failed(f"{replica}'s PostgreSQL did not stop within {wait} seconds: nothing deleted")
            sleep(every)
            waited += every
        not_primary(state(run), replica)
        run(["delete", f"pvc/{replica}", f"pod/{replica}"])
        out(f"deleted {replica}'s volume claim and pod; the operator creates a new replica from the primary")
    except Failed as e:
        problem = e
    # Lift the fence this run set, and only that one, whatever happened above.
    try:
        now = state(run)["fence"]
        if now == ours:
            run(["annotate", "cluster", CLUSTER, f"{FENCE}-"])
            out("fence lifted")
        else:
            out(f"the fence changed while this ran ({now or 'none'}); left as it is")
    except Failed as e:
        out(f"the fence may still be set ({e}); lift it with: "
            f"kubectl -n {NAMESPACE} annotate cluster {CLUSTER} {FENCE}-")
        problem = problem or e
    if problem:
        raise problem


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--context", help="kubectl context (default: the current one)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", allow_abbrev=False)
    rb = sub.add_parser("rebuild", allow_abbrev=False)
    rb.add_argument("--replica", required=True, help="the replica's pod, as check names it")
    args = ap.parse_args(argv)
    run = kubectl(args.context)
    try:
        if args.cmd == "check":
            check(run, print)
        else:
            rebuild(run, print, args.replica)
    except Failed as e:
        print(f"replica: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
