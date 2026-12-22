"""Read local Windows process accounting. Never run a discovered command."""
from dataclasses import dataclass
import json
import os
import re
import subprocess

from .common import Invalid

CLIENTS = {"codex", "claude", "code", "cursor", "gemini", "ada"}
RUNTIMES = {"node", "npx", "npm", "python", "python3", "uv", "uvx", "bun", "bunx", "deno", "docker"}
WRAPPERS = {"cmd", "npx", "npm", "uv", "uvx", "bunx"}
# Only these public labels can appear in the report. An arbitrary argument, directory
# name or project-specific executable name is never a display label.
PACKAGES = {
    "@modelcontextprotocol/server-filesystem": "filesystem",
    "@modelcontextprotocol/server-memory": "memory",
    "@modelcontextprotocol/server-everything": "everything",
    "@modelcontextprotocol/server-sequential-thinking": "sequential-thinking",
    "@playwright/mcp": "playwright",
    "@upstash/context7-mcp": "context7",
    "chrome-devtools-mcp": "chrome-devtools",
    "mcp-server-fetch": "fetch",
    "mcp-server-git": "git",
    "mcp-server-time": "time",
    "mcp-server-sqlite": "sqlite",
    "github-mcp-server": "github",
    "mcp-proxy": "proxy",
}
TARGETS = RUNTIMES | {key for key in PACKAGES if "/" not in key}
VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    start: int
    private: int | None
    working: int | None
    client: str = ""
    package: str = ""
    version: str = ""
    wrapper: bool = False
    http: bool = False
    partial: bool = False
    unclassified: bool = False


def classify(name, argv):
    """Match only executable names or a supported launcher's positional target."""
    name = name.lower().removesuffix(".exe")
    fields = dict(client=name if name in CLIENTS else "", wrapper=name in WRAPPERS)
    if name == "docker":
        if argv[1:4] == ["mcp", "gateway", "run"]:
            fields["package"] = "docker-mcp-gateway"
        elif not argv:
            fields["partial"] = True
    elif name in PACKAGES:
        fields["package"] = PACKAGES[name]
        if not argv:
            fields["partial"] = True
    elif name in RUNTIMES:
        if len(argv) < 2:
            return dict(fields, partial=True)
        args = argv[1:]
        first = args[0].lower().replace("\\", "/")
        if first.rsplit("/", 1)[-1] in ("npx-cli.js", "npm-cli.js"):
            fields["wrapper"] = True
            args = args[1:]
        if fields["wrapper"]:
            while args and args[0] in ("exec", "run", "--yes", "-y", "--", "--quiet"):
                args = args[1:]
        elif name.startswith("python") and args[0] == "-m":
            args = args[1:]
        if not args:
            return dict(fields, unclassified=True)
        target = args[0].lower().replace("\\", "/")
        if "/node_modules/" in target:
            target = target.rsplit("/node_modules/", 1)[1]
            target = "/".join(target.split("/")[:2]) if target.startswith("@") else target.split("/")[0]
        elif name.startswith("python"):
            target = target.replace("_", "-")
        package, sep, version = target.rpartition("@")
        if not sep or not package:
            package, version = target, ""
        if package in PACKAGES:
            fields["package"] = PACKAGES[package]
            if VERSION.fullmatch(version):
                fields["version"] = version
    if fields.get("package"):
        for i, arg in enumerate(argv):
            if arg == "--transport" and i + 1 < len(argv):
                arg = "--transport=" + argv[i + 1]
            if arg in ("--transport=http", "--transport=streamable-http"):
                fields["http"] = True
    elif name in RUNTIMES or "mcp" in name:
        fields["unclassified"] = True
    return fields


# Only the fixed launcher set needs its launch target. Do not fetch client command
# lines, user configuration, environment, handles or process memory contents.
QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$rows = Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,CreationDate,Name,PrivatePageCount,WorkingSetSize
$lines = @{}
Get-CimInstance Win32_Process -Property ProcessId,CreationDate,CommandLine -Filter '__FILTER__' | ForEach-Object {
    if ($_.CreationDate) { $lines[$_.ProcessId] = @($_.CreationDate.Ticks, $_.CommandLine) }
}
$end = @{}
Get-CimInstance Win32_Process -Property ProcessId,CreationDate | ForEach-Object {
    if ($_.CreationDate) { $end[$_.ProcessId] = $_.CreationDate.Ticks }
}
foreach ($p in $rows) {
    $id = $p.ProcessId
    $t = if ($p.CreationDate) { $p.CreationDate.Ticks } else { 0 }
    $line = $lines[$id]
    $cmd = if ($line -and $line[0] -eq $t -and $line[1]) {
        if ($line[1] -match '__TARGETS__') { $line[1] } else { '-' }
    }
    ConvertTo-Json -Compress -InputObject @($id,$p.ParentProcessId,$t,$p.Name,$p.PrivatePageCount,$p.WorkingSetSize,($end[$id] -eq $t),$cmd)
}
"""
MARKERS = "|".join(["mcp", *(key.replace("/", r"[\\/]") for key in PACKAGES)])
QUERY = QUERY.replace("__TARGETS__", MARKERS)
QUERY = QUERY.replace("__FILTER__", " OR ".join(f"Name=''{name}.exe''" for name in sorted(TARGETS)))


def split_windows(command):
    import ctypes as c
    shell = c.WinDLL("shell32")
    free = c.WinDLL("kernel32").LocalFree
    free.argtypes = [c.c_void_p]
    free.restype = c.c_void_p
    split = shell.CommandLineToArgvW
    split.argtypes = [c.c_wchar_p, c.POINTER(c.c_int)]
    split.restype = c.POINTER(c.c_wchar_p)
    count = c.c_int()
    parts = split(command, c.byref(count))
    if not parts:
        return []
    try:
        return parts[:count.value]
    finally:
        free(parts)


def snapshot():
    if os.name != "nt":
        raise Invalid("diagnose-mcp requires Windows")
    try:
        shell = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", QUERY],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True)
        processes = []
        for line in result.stdout.splitlines():
            pid, parent, start, name, private, working, stable, command = json.loads(line)
            if command == "-":
                fields = dict(unclassified=True, wrapper=name.lower().removesuffix(".exe") in WRAPPERS)
            else:
                fields = classify(name, split_windows(command) if command else [])
            if not stable or not start or private is None or working is None:
                fields["partial"] = True
            processes.append(Process(pid, parent, start, private if stable else None,
                                     working if stable else None, **fields))
        if processes:
            return processes
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    raise Invalid("diagnose-mcp could not read local Windows process metadata")
