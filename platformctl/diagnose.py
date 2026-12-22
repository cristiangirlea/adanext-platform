"""Read-only local MCP process accounting. Keep session and server lifetimes separate."""
from collections import defaultdict
import hashlib
import json
import os
import sys

from . import mcp_copies, mcp_resident
from .common import Invalid
from .mcp_snapshot import snapshot

MIB = 1024 * 1024
SOURCES = {"user", "project", "plugin", "plugin-synced", "plugin-inline"}
ACTIONS = {
    "review": "Review the existing HTTP route before changing clients.",
    "compare": "If unused, disable in one project and compare a fresh session. Restore to undo.",
    "isolate": "Keep isolated until ownership, working directory, state and credential scope agree.",
}


def reference(p):
    # A local correlation handle, never a client-provided session ID.
    return hashlib.sha256(f"{p.pid}/{p.start}".encode()).hexdigest()[:16]


def annotations(stream):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    try:
        raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError
        labels = json.loads(raw, object_pairs_hook=unique)
        if isinstance(labels, dict) and all(isinstance(v, str) and v in SOURCES for v in labels.values()):
            return labels
    except (ValueError, RecursionError, OSError):
        pass
    raise Invalid("diagnose-mcp requires a JSON object of instance references and source labels")


def measured(items):
    def total(field):
        values = [getattr(p, field) for p in items]
        if None in values:
            return None
        return round(sum(values) / MIB, 3)

    return dict(processes=len(items), private_mib=total("private"), working_mib=total("working"))


def report(rows, labels=None, *, observer=None, resident=None):
    """Charge each process to at most one instance. Never infer common scope from a name."""
    labels = dict(labels or {})
    by_id = {p.pid: p for p in rows}
    if len(by_id) != len(rows):
        raise Invalid("diagnose-mcp saw duplicate process IDs, take a fresh snapshot")
    if observer in by_id and by_id[observer].start:
        # The running diagnostic's PID cannot be reused until it exits.
        hidden = {observer}
        for p in sorted(rows, key=lambda p: p.start):
            if p.parent in hidden and p.start > by_id[p.parent].start:
                hidden.add(p.pid)
        rows = [p for p in rows if p.pid not in hidden]
        by_id = {p.pid: p for p in rows}
    children = defaultdict(list)
    parents = {}
    uncertain = set()
    for p in rows:
        parent = by_id.get(p.parent)
        if not parent or parent is p:
            continue
        if not parent.start or not p.start or parent.start >= p.start:
            uncertain.update((p.pid, parent.pid))
            continue
        parents[p.pid] = parent
        children[parent.pid].append(p)

    def lineage(p):
        while p.pid in parents:
            p = parents[p.pid]
            yield p

    def incomplete(p):
        return p.partial or p.pid in uncertain or not p.start or None in (p.private, p.working)

    clients = {p.pid: p for p in rows if p.client}
    sessions = {pid: dict(client=p.client, session=reference(p), instances=0,
                          partial=incomplete(p)) for pid, p in clients.items()}
    # A launcher is evidence of a launch, not an extra instance when the
    # matching server is visible. Attribute an unmarked wrapper's other
    # children only when a marked launcher confirms their common scope.
    targets = defaultdict(list)
    markers = sorted((p for p in rows if p.package), key=lambda p: p.start, reverse=True)
    leaves = []
    for p in markers:
        if p.wrapper and targets[p.pid]:
            continue
        leaves.append(p)
        for above in lineage(p):
            if not above.wrapper or (above.package and above.package != p.package):
                break
            targets[above.pid].append(p.pid)

    roots = {}
    for p in leaves:
        root = p
        for above in lineage(p):
            if p.pid not in targets[above.pid]:
                break
            if len(targets[above.pid]) != 1:
                uncertain.add(p.pid)
                break
            if above.package or len(children[above.pid]) == 1 and parents[root.pid] == above:
                root = above
        roots[root.pid] = p

    assigned = defaultdict(list)
    for p in rows:
        if p.client:
            continue
        root = p if p.pid in roots else None
        if root is None:
            for above in lineage(p):
                if above.client:
                    if incomplete(p) or p.unclassified:
                        sessions[above.pid]["partial"] = True
                    break
                if above.pid in roots:
                    root = above
                    break
        if root:
            assigned[root.pid].append(p)

    groups = []
    families = []
    counted = []
    for pid, marker in roots.items():
        root = by_id[pid]
        members = assigned[pid]
        counted.extend(members)
        markers = [p for p in members if p.package]
        shared = any(p.http for p in markers)
        versions = {p.version for p in markers if p.version}
        partial = any(incomplete(p) for p in members) or len(versions) > 1
        owner = None
        for above in lineage(root):
            if above.client:
                owner_id = above.pid
                owner = sessions[owner_id]
                break
            # A launcher with other children may be outside the charged family.
            # Its missing or different launch evidence still matters for comparison.
            if above.pid in uncertain or (above.wrapper and (above.unclassified or above.partial or above.package)):
                partial = True
        if shared:
            owner = None
        elif owner is None:
            partial = True
        else:
            owner["instances"] += 1
            partial |= incomplete(clients[owner_id])
            owner["partial"] |= partial
        ref = reference(marker)
        source = labels.pop(ref, "unknown")
        action = "review" if shared else "compare" if source == "project" and not partial else "isolate"
        groups.append(dict(instance=ref, server=marker.package, version=next(iter(versions)) if len(versions) == 1
                           else "unknown", source=source, client="shared" if shared else owner["client"] if owner
                           else "unknown", session=owner["session"] if owner else None,
                           partial=partial, action=action, **measured(members)))
        families.append((groups[-1], members))
    if labels:
        raise Invalid("diagnose-mcp source labels must match current instance references")
    for session in sessions.values():
        if session["partial"] and session["instances"] == 0:
            session["instances"] = None
    result = dict(
        schema=1, sessions=sorted(sessions.values(), key=lambda s: s["session"]),
        groups=sorted(groups, key=lambda g: g["instance"]), actions=ACTIONS,
        partial=any(s["partial"] for s in sessions.values()) or any(g["partial"] for g in groups),
        totals=dict(instances=len(groups), **measured(counted)),
    )
    if resident is not None:
        result["schema"] = 2
        result["comparison"] = mcp_copies.compare(families, resident)
        result["partial"] |= any(row["incomplete"] for row in result["comparison"]["rows"])
    return result


def table(data):
    def value(x):
        return "?" if x is None else str(x)

    def numbers(row):
        return " ".join(value(row[key]) for key in ("processes", "private_mib", "working_mib"))

    lines = ["Client Session Instances Status"]
    for row in data["sessions"]:
        status = "partial" if row["partial"] else "observed"
        lines.append(f'{row["client"]} {row["session"]} {value(row["instances"])} {status}')
    lines.append("Server Version Client Session Instance Source Processes PrivateMiB WorkingMiB Action Status")
    for g in data["groups"]:
        fields = " ".join(value(g[k]) for k in ("server", "version", "client", "session", "instance", "source"))
        status = "partial" if g["partial"] else "observed"
        lines.append(f'{fields} {numbers(g)} {g["action"]} {status}')
    totals = data["totals"]
    lines.append(f'Total instances {totals["instances"]} | Processes PrivateMiB WorkingMiB {numbers(totals)}')
    lines.append("Partial measurements" if data["partial"] else "Observed supported processes")
    for action in sorted({g["action"] for g in data["groups"]}):
        lines.append(f"{action} - {ACTIONS[action]}")
    return "\n".join(lines)


def command(args):
    labels = annotations(sys.stdin) if args.sources else {}
    extended = args.duplicates or not args.json
    result = report(snapshot(), labels, observer=os.getpid(),
                    resident=mcp_resident.reader() if extended else None)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(mcp_copies.summary(result["comparison"]))
        if args.duplicates:
            if result["partial"]:
                print("Partial measurements")
        else:
            print(table(result))
    return 0
