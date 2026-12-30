# Measure local MCP processes

Run from the checkout on Windows with Python 3.11 or newer and Windows PowerShell.
No elevated shell, gateway, cluster or container runtime is needed.

```powershell
python -m platformctl diagnose-mcp
python -m platformctl diagnose-mcp --json
```

The command takes a local process snapshot and exits. It uses a fixed PowerShell
query with profiles disabled. It reads process names, parent relationships, creation
times, memory counters and launch arguments for selected executables. It checks
creation times again to catch exits and reused process IDs. It never runs a discovered
command, contacts a server, opens client configuration or changes a session.

## Find repeated launches

Run `python -m platformctl diagnose-mcp --duplicates` to see only the comparison.
The default table also starts with this summary. Add `--json` to `--duplicates` for
schema 2. Plain `--json` keeps the original schema 1.

Read one row as a set of observed launches. Owners are client process references
followed by their copy counts. Match the references to the full session table.
The nearest recognized client in the verified parent chain owns the launch.
Desktop renderer and utility subprocesses with a leading `--type=` role are
excluded as owners. A client can serve more than one project or conversation.

Identical launches without registration labels appear as observed repeats. Each
keeps its own measurements. To model savings, verify that the registrations refer
to the same workload, then supply the corresponding instance labels with
`--sources` as shown below. Leave unrelated instances unlabeled. A source
category alone does not establish a common project or identity.

The comparison keeps different clients, supplied registration sources, versions
and launch arguments separate. Only matching recognized server and launcher
arguments are compared, in memory. An unmarked shell, the working directory,
inherited environment and credential scope can differ even within one row.
The report cannot verify that sharing is safe. Uncertain ownership, incomplete
launch evidence and explicitly shared HTTP routes stay separate. Missing desktop role information
makes the owner uncertain. Unclassified runtime launchers cannot contribute
to savings. The `observed_repeats` counts are separate from the labeled sets.

- `PrivateRAM` is the sum of private resident pages for each process in the set.
  Windows reports this through
  [PROCESS_MEMORY_COUNTERS_EX2](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-process_memory_counters_ex2).
  An unavailable counter, a changed process lifetime or denied access leaves
  the value unknown. Both the creation time and the counter are checked.
- `Commit` measures private committed memory. A committed page can be outside
  physical RAM. Adding the committed and resident figures would count memory twice.
- `ExtraRAM` and `ExtraCommit` model keeping the copy with the largest private
  working set in each repeated set. For two synthetic copies using 30 and 45 MiB
  of private RAM, the estimate is 30 MiB. Both estimates exclude the same survivor.
  A missing resident reading excludes the entire set from estimated totals.
  A question mark also covers singletons with no estimate to make.
- `comparison.rows` lists member references, owners with counts and memory, and
  evidence. The summary distinguishes repeated sets from those with usable
  measurements. Estimates are conditional on one copy handling all clients
  without extra memory. Actual savings require a fresh measurement after an
  operator-approved change.

The collector recognizes Windows MCP shims, selected Node package entry points
and Python launches of `plugin_server.py`. A Windows npm shim can start Node
through `node_modules/.bin//../<package>/dist/index.js`. For supported packages
the shim and its matching worker count as one launch. The comparison still
uses the original arguments, including the path, to distinguish launches.
If a Node option precedes the script or the script is unrecognized, the
launcher alone cannot establish a repeat or a savings estimate.
The collector checks executable targets for `npx` and `npm exec`. A project
script name passed to `npm run` does not identify the executable it runs.

Python launches of `plugin_server.py` appear as `plugin-server`
script candidates. Check the client registration before attributing one to a
plugin. Paths and argument comparison keys remain outside the output.

## Compare memory over time

From the checkout on Windows, collect twelve samples in the foreground. Keep the
file outside the checkout. Use a fresh name for each run.

```powershell
$log = Join-Path $env:TEMP ("memory-" + [guid]::NewGuid() + ".jsonl")
python -m platformctl memory-history --samples 12 --interval 10 |
    ForEach-Object { Add-Content -LiteralPath $log -Value $_ -Encoding utf8 -ErrorAction Stop }
Get-Content -LiteralPath $log | ConvertFrom-Json | ForEach-Object {
    [pscustomobject]@{
        Time = $_.utc
        CommitMiB = $_.system.commit_mib
        AvailableMiB = $_.system.available_mib
        MCPMiB = $_.mcp.private_mib
        Partial = $_.mcp.partial
        VMMiB = $_.categories.vmmem.private_mib
    }
} | Format-Table
```

The command flushes a schema 1 JSON object to stdout per sample. Only the shell
example saves data. Choose 1–1440 samples. The first starts immediately. The wait
after each completed read is 5–60 seconds (default 30), with no wait at the end.
Ctrl+C stops collection. A failed read or write stops with an error. Earlier complete lines
remain usable. Discard any truncated final line after a write failure. Use the UTC start times for comparisons because reads take time.

- `system` reports physical total and available RAM, current commit, current limit,
  peak commit since boot, and paged and nonpaged kernel pools in MiB. The
  [Windows counters](https://learn.microsoft.com/en-us/windows/win32/api/psapi/ns-psapi-performance_information)
  are read just before the process snapshot. A peak can predate the series.
- `categories` groups that snapshot by executable name into known clients and
  runtimes, browser, WebView, JVM, Vmmem (including VmmemWSL) and other.
  A category counts measured processes and reports the number missing a stable
  reading separately. Totals cover measured rows only and are null if all are
  missing. Absent categories had no observed rows. This view includes the sampler.
- `mcp` shows recognized instances and processes from the same diagnostic as
  above, excluding the observer. Check `partial` before comparing samples.
  These processes overlap the categories. Neither view identifies past owners.
  In both views `private_mib` measures private commit and `working_mib` includes
  shared resident pages. Do not add these views or equate them with system use.

Compare changes in commit over the same interval. If MCP grows too, run
`diagnose-mcp --duplicates` while the increase is visible to inspect current owners.
A correlation alone cannot establish cause. The stream omits raw names, paths,
arguments and identifiers. Keep the timing and usage data private.

## Compare sessions

1. Capture the table before changing a project. Find the client and the opaque
   session and instance references. They identify process lifetimes on this host.
   A client process may serve several conversations. References are correlation
   handles, not conversation IDs or credentials. Keep captures local.
2. If a server is unused in one project, disable only that registration through
   the client. Keep the original value so you can restore it. Open a fresh session
   and capture again. An older client can keep its children until it closes.
3. Compare new session rows separately. Zero means no recognized server in the
   observed process tree. A question mark means unknown. A partial result cannot
   establish absence. Check other clients and older sessions separately.

For example, two synthetic sessions each running one launcher, one server and one
helper give two instances and six processes. A single observed HTTP backend has
a separate row. Client connections do not add backend copies. Never share on
package name alone. Check project, working directory, identity, credential scope
and whether the service keeps state. Keep them separate when in doubt.

## Coverage and provenance

The [collector](../platformctl/mcp_snapshot.py) recognizes selected client
executables and a fixed list of public package targets. It supports common Node
package entry points, npx, uvx, Python modules, direct server executables and
the local Docker MCP gateway command. Only an explicit HTTP or streamable HTTP
transport flag identifies a shared backend. It does not discover remote backends,
inspect containers or prove that a port accepts calls. Custom launchers, renamed
binaries, unsupported argument layouts and processes outside the observed tree
can be missed. A process name is evidence for accounting only.

Each recognized launch keeps its own row even across identical package versions.
A launcher chain and its helpers contribute memory once. Conflicting start times,
an unavailable counter, a vanished process or unresolved client can make a result
partial. The process totals are observations. Only the comparison models potential savings.

A process tree alone cannot establish registration provenance. Source defaults to
`unknown`. After checking the registration in the client, optionally supply a JSON
object on stdin mapping current instance references to `user`, `project`, `plugin`,
`plugin-synced` or `plugin-inline`. For example, replace both synthetic references
with current instances of the same verified registration.

```powershell
'{"0123456789abcdef":"plugin-inline","123456789abcdef0":"plugin-inline"}' | python -m platformctl diagnose-mcp --duplicates --sources --json
```

These labels are operator assertions. Do not pipe configuration or secrets into
this command. Unknown references and unsupported labels fail without echoing input.

## Output and measurement

JSON schema 1 has `sessions`, `groups`, `totals`, `partial` and an `actions` lookup.
Each group is one observed instance. Its process count includes assigned helpers.
Private committed memory (`private_mib`) and working set (`working_mib`) use
1,048,576 bytes per MiB and round after summation. A working set can include
shared pages counted in another process. A missing measurement is null in JSON
and `?` in text. Totals cover detected processes only. Versions are shown only
when an explicit numeric package version is visible in the launch target.
No raw argument, directory, prompt, identifier from the client or header appears
in the report.

Run the synthetic case on any development host with the standard library.

```console
python -m unittest discover -s tests -p diagnose_test.py -k forty_sessions
```

An earlier 64-bit Windows smoke measured the command from Python entry through JSON
decoding. A temporary Windows job tracked peak committed memory for the diagnostic
process and its child together. The synthetic case included the test fixture and
mocked the snapshot. It took 0.328 seconds and peaked at 19.02 MiB for 40 instances
and 120 processes. A separate live `python -m platformctl diagnose-mcp --json`
sample took 4.866 seconds and peaked at 101.18 MiB including PowerShell. That sample
was partial. These are diagnostic overhead measurements on one host. They are
unrelated to the servers' reported memory use.
