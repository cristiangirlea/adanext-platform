"""Translate a bounded set of workstation profiles into one loopback gateway config."""
from pathlib import Path
from urllib.parse import urlsplit
import os
import platform
import re
import sys
import tomllib

from platformctl.common import Invalid
from platformctl.workstation import MAX_BYTES, preview


# Published agentgateway v1.8.1 release assets, distinct from the OCI digest.
PINS = {
    "linux": "69ed119d794b772eaeab84e7384043a8557c3b336c7a1988284ad682549bb191",
    "win32": "67d99d62fd7faadab39ad70c03e2a50983d4fc8c02470309912fed16441f7b8b",
}
BINARY = "agentgateway.exe" if os.name == "nt" else "agentgateway"
MAX_SERVICES = 32
KEEP_ALIVE = "5s"


def require_platform():
    if sys.platform not in PINS or platform.machine().lower() not in ("x86_64", "amd64"):
        raise Invalid("use Linux or Windows on amd64 with the pinned gateway release")


def read_profile(data):
    if len(data) > MAX_BYTES:
        raise Invalid("keep the service profile within 16 KiB")
    try:
        profile = tomllib.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Invalid("provide a valid UTF-8 service profile") from None
    if set(profile) != {"gateway", "admin", "metrics", "readiness", "service"}:
        raise Invalid("provide gateway, admin, metrics, readiness and service tables")
    services = profile.pop("service")
    if not isinstance(services, list) or not 1 <= len(services) <= MAX_SERVICES:
        raise Invalid("provide 1 to 32 service tables")
    result = {}
    ports = set()
    for row in services:
        if not isinstance(row, dict) or set(row) != {"name", "backend", "command"}:
            raise Invalid("each service needs name, backend and command")
        name, port, argv = row["name"], row["backend"], row["command"]
        route = preview(dict(profile, service=name, backend=port))
        if os.name == "nt" and re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[1-9]", name):
            raise Invalid("choose a service name that is not a reserved Windows device")
        if name in result or port in ports:
            raise Invalid("give each service a unique name and backend port")
        if (not isinstance(argv, list) or not argv
                or any(not isinstance(a, str) or not a or any(c in a for c in "\r\n\0") for a in argv)
                or not Path(argv[0]).is_absolute() or not Path(argv[0]).is_file()
                or (os.name == "nt" and Path(argv[0]).suffix.lower() != ".exe")):
            raise Invalid("use a command array starting with an absolute executable file")
        ports.add(port)
        result[name] = (route, port, argv)
    return result


def configuration(services, digest):
    routes = []
    for name, (route, _, _) in services.items():
        routes.append({
            "name": name,
            "matches": [{"path": {"exact": f"/{name}/mcp"}}],
            "policies": {"apiKey": {
                "mode": "strict", "keys": [{"keyHash": "sha256:" + digest}],
                "location": {"header": {"name": "Authorization", "prefix": "Bearer "}},
            }},
            "backends": [{"mcp": {
                "dnsRebindingProtection": True,
                "sseKeepAlive": KEEP_ALIVE,
                "targets": [{"name": name, "mcp": {"host": route["backend_url"]},
                             "policies": {"backendAuth": {"key": {"file": f"{name}.token"}}}}],
            }}],
        })
    first = next(iter(services.values()))[0]
    endpoint = urlsplit(first["client_url"])
    listeners = first["listeners"]
    return {
        "config": {"adminAddr": listeners["admin"], "statsAddr": listeners["metrics"],
                   "readinessAddr": listeners["readiness"], "enableIpv6": False},
        "gateways": {"default": {"bindAddress": endpoint.hostname, "port": endpoint.port}},
        "routes": routes,
    }
