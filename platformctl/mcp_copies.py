"""What-if accounting for repeated launches. No configuration or process changes."""
from collections import defaultdict

MIB = 1024 * 1024


def _sum(values):
    return None if None in values else sum(values)


def _mib(value):
    return None if value is None else round(value / MIB, 3)


def compare(families, resident):
    """Match within one client and launch shape. Never export comparison keys."""
    buckets = defaultdict(list)
    observed = defaultdict(int)
    for group, members in families:
        launches = tuple(sorted(p.launch for p in members if p.package))
        signature = tuple(group[k] for k in ("server", "version", "client", "source"))
        # A filtered Node command can hide a different child of the same npm launcher.
        incomplete = (group["partial"] or not all(launches)
                      or any(p.unclassified and (p.wrapper or p.category == "node") for p in members))
        if group["session"] and not incomplete:
            observed[signature, launches] += 1
        eligible = group["session"] and not incomplete and group["source"] != "unknown"
        # A repeated shape is observable even when its registrations are unknown.
        key = (signature, launches, None if eligible else group["instance"], incomplete)
        ram = _sum([resident(p) for p in members])
        commit = _sum([p.private for p in members])
        group["resident_mib"] = _mib(ram)
        buckets[key].append((group, ram, commit))

    rows = []
    estimates = []
    for (signature, _, _, incomplete), instances in buckets.items():
        server, version, client, source = signature
        instances.sort(key=lambda i: i[0]["instance"])
        measured = _sum([ram for _, ram, _ in instances])
        repeated = len(instances) > 1
        extra_ram = extra_commit = None
        if repeated and measured is not None:
            # Keep the largest private working set. Model the same survivors for
            # both metrics, including when private commit and residency disagree.
            keep = max(instances, key=lambda i: (i[1], i[2]))
            extra_ram = measured - keep[1]
            extra_commit = sum(i[2] for i in instances) - keep[2]
            estimates.append((extra_ram, extra_commit))
        owners = defaultdict(list)
        for group, ram, commit in instances:
            if group["session"]:
                owners[group["session"]].append((ram, commit))
        rows.append(dict(
            server=server, version=version, client=client, source=source,
            evidence="script-candidate" if server == "plugin-server" else "launch",
            instances=len(instances), processes=sum(i[0]["processes"] for i in instances),
            owners=[dict(session=ref, instances=len(items),
                         resident_mib=_mib(_sum([ram for ram, _ in items])),
                         private_mib=_mib(_sum([commit for _, commit in items])))
                    for ref, items in sorted(owners.items())],
            members=[i[0]["instance"] for i in instances],
            resident_mib=_mib(measured), private_mib=_mib(_sum([i[2] for i in instances])),
            extra_resident_mib=_mib(extra_ram), extra_commit_mib=_mib(extra_commit),
            incomplete=incomplete or measured is None,
        ))
    rows.sort(key=lambda r: (-r["instances"], r["server"], r["client"], r["members"]))
    repeated = sum(row["instances"] > 1 for row in rows)
    repeats = sorted((dict(server=sig[0], client=sig[2], instances=n)
                      for (sig, _), n in observed.items() if n > 1 and sig[3] == "unknown"),
                     key=lambda r: (r["server"], r["client"], r["instances"]))
    return dict(rows=rows, observed_repeats=repeats, repeated_sets=repeated, estimated_sets=len(estimates),
                extra_resident_mib=_mib(sum(i[0] for i in estimates)) if estimates else None,
                extra_commit_mib=_mib(sum(i[1] for i in estimates)) if estimates else None)


def summary(comparison):
    def fmt(value):
        return "?" if value is None else str(value)

    lines = ["MCP launches by client (MiB)",
             "Server  Client  Copies  Processes  PrivateRAM  Commit  ExtraRAM  ExtraCommit  Owners"]
    for row in comparison["rows"]:
        owners = ", ".join(f'{o["session"]} x{o["instances"]}' for o in row["owners"]) or "?"
        amounts = "  ".join(fmt(row[k]) for k in ("resident_mib", "private_mib",
                                                   "extra_resident_mib", "extra_commit_mib"))
        lines.append(f'{row["server"]}  {row["client"]}  {row["instances"]}  {row["processes"]}'
                     f'  {amounts}  {owners}')
    for item in comparison["observed_repeats"]:
        lines.append(f'{item["server"]} under {item["client"]}: {item["instances"]} matching launches, '
                     'registration unknown. Verify and label with --sources to estimate.')
    n = comparison["estimated_sets"]
    total = comparison["repeated_sets"]
    lines.append(f"Repeated sets {total}, measured sets {n}.")
    if n:
        lines.append(f'If one copy per measured set suffices, extra private RAM '
                     f'{comparison["extra_resident_mib"]} MiB, extra commit {comparison["extra_commit_mib"]} MiB.')
    lines.append("Unknown or inapplicable values use ?. Verify project, credentials and state before sharing.")
    if any(row["evidence"] == "script-candidate" for row in comparison["rows"]):
        lines.append("plugin-server is a script candidate. Its registration has not been verified.")
    return "\n".join(lines)
