"""Operator CLI for a local, foreground workstation gateway."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from modules.gateway.admin.workstation_service import state, supervisor
from platformctl.common import Invalid


def logon(folder):
    """Render a per-user startup command. Only the operator registers it."""
    state.checked(folder)
    state.verify(folder / state.BINARY)
    script = Path(__file__).resolve()
    argv = [sys.executable, "-IB", str(script), "serve", str(folder)]
    if any(any(c in item for c in "\r\n") for item in argv):
        raise Invalid("use single-line paths for logon")
    if os.name == "nt":
        return json.dumps({"program": argv[0], "arguments": subprocess.list2cmdline(argv[1:])})
    # systemd parses its own quoting, specifiers and environment expansion.
    command = " ".join(json.dumps(arg, ensure_ascii=False).replace("%", "%%").replace("$", "$$") for arg in argv)
    return (f"[Unit]\nDescription=Workstation MCP gateway\n\n[Service]\nExecStart={command}\n"
            "Restart=on-failure\nRestartSec=10\nKillMode=control-group\n\n[Install]\nWantedBy=default.target")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "serve", "status", "restart", "stop", "migrate", "logon"):
        command = commands.add_parser(name)
        command.add_argument("state", type=Path)
        if name == "install":
            command.add_argument("profile", type=Path)
            command.add_argument("binary", type=Path)
        elif name == "restart":
            command.add_argument("service")
        elif name == "migrate":
            command.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            state.install(args.state, args.profile, args.binary)
            print("installed")
        elif args.command == "serve":
            supervisor.serve(args.state)
        elif args.command == "logon":
            print(logon(args.state))
        elif args.command == "migrate":
            state.migrate(args.state, args.destination)
            print("migrated")
        else:
            print(json.dumps(supervisor.control(args.state, args.command, getattr(args, "service", None))))
        return 0
    except Invalid as error:
        print(f"workstation: {error}", file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("workstation: check the service profile, state files and access rights", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
