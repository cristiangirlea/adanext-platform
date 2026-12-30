"""Read local Windows process accounting. Never run a discovered command."""
from dataclasses import dataclass, field
import hashlib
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
    "windows-mcp": "windows-mcp",
    "@modelcontextprotocol/server-pdf": "pdf",
    "@wonderwhy-er/desktop-commander": "desktop-commander",
}
TARGETS = RUNTIMES | {key for key in PACKAGES if "/" not in key}
VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")
# Windows npm shims start Node via .bin\..\package\entry.js. Only accept
# that single parent step and an entry below the package, without resolving paths.
NPM_BIN_MARKER = r"node_modules[\\/]+\.bin[\\/]+"
NPM_BIN = re.compile(r"(?:^|[\\/])" + NPM_BIN_MARKER, re.I)
NPM_ENTRY = re.compile(r"\.\./((?:@[\w-]+/)?[\w-]+)/(?:[\w-]+/)*[\w-][\w.-]*\.[cm]?js")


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
    # Compare launch forms locally. Never serialize arguments or the comparison key.
    launch: bytes = field(default=b"", repr=False)
    file_time: int = 0
    category: str = "other"


def category(name):
    """Retain only a fixed public process category for memory history."""
    base = name.lower().removesuffix(".exe")
    if base in {"vmmem", "vmmemwsl"}:
        return "vmmem"
    if base in {"chrome", "msedge", "firefox"}:
        return "browser"
    if base in {"java", "javaw"}:
        return "jvm"
    if base == "msedgewebview2":
        return "webview"
    return base if base in CLIENTS | RUNTIMES | {"dotnet"} else "other"


def npm_args(launcher, args):
    """Keep the executable and its arguments, never a project script name."""
    flags = ("--yes", "-y", "--quiet")
    if launcher == "npm":
        while args and args[0] in flags:
            args = args[1:]
        if args[:1] != ["exec"]:
            return []
        args = args[1:]
    while args and args[0] in flags:
        args = args[1:]
    return args[1:] if args[:1] == ["--"] else args


def classify(name, argv):
    """Match only executable names or a supported launcher's positional target."""
    name = name.lower().removesuffix(".exe")
    fields = dict(client=name if name in CLIENTS else "", wrapper=name in WRAPPERS)
    if name == "uv" and len(argv) >= 4 and argv[1] == "--directory":
        # A local project launcher owns the same process family as its native shim.
        rest = argv[3:]
        if rest[:1] == ["run"]:
            rest = rest[1:]
            while rest and rest[0] in ("--frozen", "--locked", "--offline", "--quiet"):
                rest = rest[1:]
            if rest[:1] == ["windows-mcp"]:
                fields.update(package="windows-mcp", wrapper=True)
    elif name == "docker":
        if argv[1:4] == ["mcp", "gateway", "run"]:
            fields["package"] = "docker-mcp-gateway"
        elif not argv:
            fields["partial"] = True
    elif name in PACKAGES:
        fields["package"] = PACKAGES[name]
        if name == "windows-mcp":
            fields["wrapper"] = True
        if not argv:
            fields["partial"] = True
    elif name == "node" and len(argv) > 1 and argv[1].startswith("-"):
        # Node options may consume arguments. Never guess which one is the script.
        return dict(fields, wrapper=True, unclassified=True)
    elif name in RUNTIMES:
        if len(argv) < 2:
            return dict(fields, partial=True)
        args = argv[1:]
        first = args[0].lower().replace("\\", "/")
        launcher = name
        script = first.rsplit("/", 1)[-1]
        if name == "node" and script in ("npx-cli.js", "npm-cli.js") and not NPM_BIN.search(first):
            launcher = script.removesuffix("-cli.js")
            fields["wrapper"] = True
            args = args[1:]
        if launcher in ("npm", "npx"):
            args = npm_args(launcher, args)
        elif fields["wrapper"]:
            while args and args[0] in ("exec", "run", "--yes", "-y", "--", "--quiet"):
                args = args[1:]
        elif name.startswith("python") and args[0] == "-m":
            args = args[1:]
        if name.startswith("python"):
            while args and args[0] in ("-B", "-u", "-I", "-E", "-s"):
                args = args[1:]
        if not args:
            return dict(fields, unclassified=True)
        target = args[0].lower().replace("\\", "/")
        if shim := NPM_BIN.search(target):
            # Validate the entire target, including after npm launcher options.
            # Only a direct Node invocation can run a shim's JavaScript entry.
            entry = re.sub(r"/+", "/", target[shim.end():])
            direct = name == "node" and not fields["wrapper"]
            match = NPM_ENTRY.fullmatch(entry) if direct else None
            target = match[1] if match else entry.removesuffix(".cmd")
            fields["wrapper"] = True
            if args[0].startswith("-") or target not in PACKAGES or "/node_modules/" in entry:
                return dict(fields, unclassified=True)
        elif name.startswith("python") and target.endswith("/plugin_server.py"):
            # A script filename alone is a candidate, not verified registration.
            fields["package"] = "plugin-server"
        elif name.startswith("python") and target.endswith("/windows-mcp.exe"):
            fields.update(package="windows-mcp", wrapper=True)
        elif "/node_modules/" in target:
            if args[0].startswith("-"):
                return dict(fields, wrapper=True, unclassified=True)
            target = target.rsplit("/node_modules/", 1)[1].lstrip("/")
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
        if argv:
            fields["launch"] = hashlib.sha256(json.dumps(argv).encode()).digest()
        for i, arg in enumerate(argv):
            if arg == "--transport" and i + 1 < len(argv):
                arg = "--transport=" + argv[i + 1]
            if arg in ("--transport=http", "--transport=streamable-http"):
                fields["http"] = True
    elif name in RUNTIMES or "mcp" in name:
        fields["unclassified"] = True
        if name == "node" and any(NPM_BIN.search(arg) for arg in argv[2:]):
            fields["wrapper"] = True
    return fields


# Reduce client role data inside the collector. No client command line crosses
# the pipe. Only selected runtime commands are parsed for their launch targets.
QUERY = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$rows = Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,CreationDate,Name,PrivatePageCount,WorkingSetSize
$lines = @{}
Get-CimInstance Win32_Process -Property ProcessId,CreationDate,CommandLine -Filter '__FILTER__' | ForEach-Object {
    if ($_.CreationDate) { $lines[$_.ProcessId] = @($_.CreationDate.Ticks, $_.CommandLine) }
}
$roles = @{}
Get-CimInstance Win32_Process -Property ProcessId,CreationDate,CommandLine -Filter '__CLIENTS__' | ForEach-Object {
    if ($_.CreationDate -and -not [string]::IsNullOrWhiteSpace($_.CommandLine)) {
        $roles[$_.ProcessId] = @($_.CreationDate.Ticks, ($_.CommandLine -match '__HELPER__'))
    }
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
    $role = $roles[$id]
    $seen = if ($role) { $role[0] } else { 0 }
    $helper = if ($role) { $role[1] } else { $false }
    $fileTime = if ($t) { $p.CreationDate.ToFileTimeUtc() } else { 0 }
    ConvertTo-Json -Compress -InputObject @($id,$p.ParentProcessId,$t,$p.Name,$p.PrivatePageCount,$p.WorkingSetSize,($end[$id] -eq $t),$cmd,$fileTime,$seen,$helper)
}
"""
HELPER = r'^\s*(?:"[^"]+"|\S+)\s+--type=[\w-]+(?:\s|$)'
QUERY = QUERY.replace("__HELPER__", HELPER)
# Keep unknown shims visible too. Otherwise the launcher alone could look like
# sufficient evidence for a comparison even when the actual entry is unknown.
MARKERS = "|".join(["mcp", "plugin_server[.]py", NPM_BIN_MARKER,
                    *(key.replace("/", r"[\\/]") for key in PACKAGES)])
QUERY = QUERY.replace("__TARGETS__", MARKERS)
QUERY = QUERY.replace("__CLIENTS__", " OR ".join(f"Name=''{name}.exe''" for name in sorted(CLIENTS)))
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
            (pid, parent, start, name, private, working, stable, command,
             file_time, seen, helper) = json.loads(line)
            if name.lower().removesuffix(".exe") in CLIENTS and (not seen or seen != start):
                # Stop the ancestry walk here rather than guessing through a missing role.
                fields = dict(client="unknown", partial=True)
            elif helper and seen == start and name.lower().removesuffix(".exe") in CLIENTS:
                fields = {}
            elif command == "-":
                fields = dict(unclassified=True, wrapper=name.lower().removesuffix(".exe") in WRAPPERS)
            else:
                fields = classify(name, split_windows(command) if command else [])
            if not stable or not start or private is None or working is None:
                fields["partial"] = True
            processes.append(Process(pid, parent, start, private if stable else None,
                                     working if stable else None, file_time=file_time, category=category(name), **fields))
        if processes:
            return processes
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    raise Invalid("diagnose-mcp could not read local Windows process metadata")
