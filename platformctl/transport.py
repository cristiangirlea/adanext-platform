"""Convert one standalone MCP registration. Never start the registered command."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import tomllib

from . import workstation
from .common import Invalid


LIMIT = 65536
MODES = ("auto", "prompt", "writes", "approve")
TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def arguments(sub):
    parser = sub.add_parser("transport", allow_abbrev=False,
                            help="prepare a standalone MCP client file or restore its original bytes")
    operations = parser.add_subparsers(dest="direction", required=True)
    for direction in ("http", "stdio"):
        cmd = operations.add_parser(direction, allow_abbrev=False)
        cmd.add_argument("profile", help="workstation HTTP profile in TOML")
        cmd.add_argument("original", help="original standalone stdio file (.toml or .json)")
        if direction == "stdio":
            cmd.add_argument("--http", required=True, action="append", help="unchanged HTTP file")
            cmd.add_argument("--receipt", required=True, action="append", help="digest from the HTTP conversion")
        cmd.add_argument("--out", required=True, action="append", help="new file of the same format")


def read(path, limit=LIMIT):
    try:
        if not path.is_file():
            raise Invalid("use regular files for the profile and registrations")
        with path.open("rb") as source:
            data = source.read(limit + 1)
    except (OSError, ValueError):
        raise Invalid("check input file paths and read permissions") from None
    if len(data) > limit:
        raise Invalid(f"keep each input within {limit // 1024} KiB for this file type")
    return data


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Invalid("remove duplicate JSON keys")
        result[key] = value
    return result


def decode(raw, kind):
    try:
        text = raw.decode("utf-8-sig")
        if kind == ".json":
            return json.loads(text, object_pairs_hook=unique)
        return tomllib.loads(text)
    except (ValueError, RecursionError, OverflowError):
        raise Invalid("provide a valid UTF-8 registration in the selected format") from None


def tool_name(value):
    return isinstance(value, str) and TOOL.fullmatch(value)


def positive(value):
    return type(value) is int and 0 < value <= 2147483647


def supported(key, value):
    if key in ("enabled", "required"):
        return type(value) is bool
    if key in ("startup_timeout_sec", "tool_timeout_sec"):
        return positive(value)
    if key in ("enabled_tools", "disabled_tools"):
        return (isinstance(value, list) and all(map(tool_name, value))
                and len(set(value)) == len(value))
    if key == "default_tools_approval_mode":
        return value in MODES
    if key == "tools":
        if not isinstance(value, dict):
            return False
        for name, options in value.items():
            if not tool_name(name) or not isinstance(options, dict) or not options:
                return False
            if set(options) - {"approval_mode", "output_token_limit"}:
                return False
            if "approval_mode" in options and options["approval_mode"] not in MODES:
                return False
            if "output_token_limit" in options and not positive(options["output_token_limit"]):
                return False
        return True
    return False


def toml_http(name, entry):
    # The supported scalar and array values have the same spelling in TOML and JSON.
    lines = [f"[mcp_servers.{name}]"]
    for key in sorted(entry):
        if key != "tools":
            lines.append(f"{key} = {json.dumps(entry[key])}")
    if "tools" in entry:
        lines.append(f"\n[mcp_servers.{name}.tools]")
        for tool, options in sorted(entry["tools"].items()):
            for key, value in sorted(options.items()):
                lines.append(f"{json.dumps(tool)}.{key} = {json.dumps(value)}")
    return ("\n".join(lines) + "\n").encode()


def convert(raw, kind, profile):
    name = profile["service"]
    root = "mcpServers" if kind == ".json" else "mcp_servers"
    doc = decode(raw, kind)
    if (not isinstance(doc, dict) or set(doc) != {root} or not isinstance(doc[root], dict)
            or set(doc[root]) != {name} or not isinstance(doc[root][name], dict)):
        raise Invalid("supply exactly one MCP registration matching the profile service")
    entry = doc[root][name]
    command = entry.pop("command", None)
    args = entry.pop("args", [])
    if (not isinstance(command, str) or not command.strip() or "\0" in command
            or not isinstance(args, list) or not all(isinstance(s, str) and "\0" not in s for s in args)):
        raise Invalid("provide a stdio command and optional string arguments")
    if kind == ".json":
        if entry.pop("type", "stdio") != "stdio" or entry:
            raise Invalid("use only command, args and optional stdio type in JSON")
        entry["type"] = "http"
    elif not all(supported(key, value) for key, value in entry.items()):
        raise Invalid("check the supported TOML client and tool options")
    entry["url"] = profile["client_url"]
    if kind == ".json":
        result = (json.dumps(doc, indent=2) + "\n").encode()
    else:
        result = toml_http(name, entry)
    if len(result) > LIMIT or decode(result, kind) != doc:
        raise Invalid("cannot represent this registration within the supported format and size")
    return result


def receipt(*parts):
    digest = hashlib.sha256(b"platformctl transport v1\n")
    for part in parts:
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


def publish(path, data):
    # Publish a complete new file without a check-then-replace race.
    published = False
    try:
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".transport-") as folder:
            temp = Path(folder, "registration")
            with temp.open("xb") as output:
                output.write(data)
            temp.chmod(0o600)
            os.link(temp, path)
            published = True
    except (OSError, ValueError) as error:
        if published:
            print("warning: output published, check temporary file cleanup", file=sys.stderr)
            return
        if isinstance(error, FileExistsError):
            raise Invalid("choose a new output file, existing files are never replaced") from None
        raise Invalid("use an existing writable output directory with hard link support") from None


def command(args, check_path):
    restore = args.direction == "stdio"
    if len(args.out) != 1 or (restore and (len(args.http) != 1 or len(args.receipt) != 1)):
        raise Invalid("supply each transport option exactly once")
    original, out = Path(args.original), Path(args.out[0])
    kind = original.suffix.lower()
    if kind not in (".json", ".toml") or out.suffix.lower() != kind:
        raise Invalid("use the same .json or .toml extension for every client file")
    try:
        check_path(str(out))
    except (Invalid, OSError, ValueError):
        raise Invalid("write to a plain folder and file without links") from None
    settings = read(Path(args.profile), workstation.MAX_BYTES)
    profile = workstation.parse(settings)
    source = read(original)
    candidate = convert(source, kind, profile)
    fingerprint = receipt(settings, source, candidate)
    if restore:
        current = Path(args.http[0])
        if (current.suffix.lower() != kind or args.receipt[0] != fingerprint
                or read(current) != candidate):
            raise Invalid("check the original profile, stdio file, HTTP file and conversion receipt")
        publish(out, source)
    else:
        publish(out, candidate)
        print(fingerprint)
    return 0
