"""Preview one workstation service without reading installed settings or opening sockets."""
import json
import re
import tomllib

from .common import Invalid


PORTS = ("gateway", "backend", "admin", "metrics", "readiness")
MAX_BYTES = 16384
HOST = "127.0.0.1"


def preview(settings):
    if set(settings) != {"service", *PORTS}:
        raise Invalid("provide exactly service, gateway, backend, admin, metrics and readiness")
    name = settings["service"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?", name):
        raise Invalid("service must be 1-32 lowercase ASCII letters, digits or hyphens, "
                      "starting with a letter and ending with a letter or digit")
    for field in PORTS:
        port = settings[field]
        if type(port) is not int or not 1024 <= port <= 65535:
            raise Invalid(f"{field} must be an integer port from 1024 to 65535")
    if len({settings[field] for field in PORTS}) != len(PORTS):
        raise Invalid("use five distinct ports")
    return {
        "service": name,
        "transport": "streamable-http",
        "client_url": f"http://{HOST}:{settings['gateway']}/{name}/mcp",
        "backend_url": f"http://{HOST}:{settings['backend']}/mcp",
        "listeners": {field: f"{HOST}:{settings[field]}" for field in ("admin", "metrics", "readiness")},
    }


def load(path):
    try:
        with open(path, "rb") as source:
            data = source.read(MAX_BYTES + 1)
    except (OSError, ValueError):
        raise Invalid("check the workstation profile path and read permissions") from None
    return parse(data)


def parse(data):
    if len(data) > MAX_BYTES:
        raise Invalid("keep the workstation profile within 16 KiB")
    try:
        settings = tomllib.loads(data.decode("utf-8"))
    except (ValueError, RecursionError, OverflowError):
        raise Invalid("provide a valid UTF-8 TOML workstation profile") from None
    return preview(settings)


def command(args):
    print(json.dumps(load(args.profile), sort_keys=True, indent=2))
    return 0
