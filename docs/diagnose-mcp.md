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
partial. No total estimates how much memory a change would save.

A process tree alone cannot establish registration provenance. Source defaults to
`unknown`. After checking the registration in the client, optionally supply a JSON
object on stdin mapping current instance references to `user`, `project`, `plugin`,
`plugin-synced` or `plugin-inline`. For example, replace this synthetic reference
with one from the last capture.

```powershell
'{"0123456789abcdef":"plugin-inline"}' | python -m platformctl diagnose-mcp --sources --json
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

One 64-bit Windows smoke measured the command from Python entry through JSON
decoding. A temporary Windows job tracked peak committed memory for the diagnostic
process and its child together. The synthetic case included the test fixture and
mocked the snapshot. It took 0.328 seconds and peaked at 19.02 MiB for 40 instances
and 120 processes. A separate live `python -m platformctl diagnose-mcp --json`
sample took 4.866 seconds and peaked at 101.18 MiB including PowerShell. That sample
was partial. These are diagnostic overhead measurements on one host. They are
unrelated to the servers' reported memory use.
