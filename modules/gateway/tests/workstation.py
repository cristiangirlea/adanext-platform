"""Run a two-client MCP check in a disposable, offline Linux network namespace."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
from urllib.parse import urlsplit

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from platformctl import workstation
from platformctl.common import Invalid


GATEWAY = ("cr.agentgateway.dev/agentgateway:v1.8.1@sha256:"
           "d6298255637ec9712b02287d7eb097dc419dd2093b0946567714b51838b9b695")
PYTHON = ("docker.io/library/python:3.12-slim@sha256:"
          "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016")
ISOLATION = ("--pull", "never", "--platform", "linux/amd64", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--user", "65532:65532", "--memory", "256m", "--pids-limit", "128", "--cpus", "1")


class Failed(Exception):
    pass


SAMPLE = {"service": "inventory", "gateway": 18080, "backend": 18081,
          "admin": 15000, "metrics": 15020, "readiness": 15021}


def configuration(digest, profile):
    client = urlsplit(profile["client_url"])
    listeners = profile["listeners"]
    name = profile["service"]
    return {
        "config": {"adminAddr": listeners["admin"], "statsAddr": listeners["metrics"],
                   "readinessAddr": listeners["readiness"],
                   "enableIpv6": False},
        "gateways": {"default": {"bindAddress": client.hostname, "port": client.port}},
        "routes": [{
            "name": name,
            "matches": [{"path": {"exact": client.path}}],
            "policies": {"apiKey": {
                "mode": "strict", "keys": [{"keyHash": "sha256:" + digest}],
                "location": {"header": {"name": "Authorization", "prefix": "Bearer "}},
            }},
            "backends": [{"mcp": {
                "dnsRebindingProtection": True,
                "targets": [{"name": name, "mcp": {"host": profile["backend_url"]}}],
            }}],
        }],
    }


def docker(*args, data=b"", timeout=20):
    try:
        result = subprocess.run(["docker", *args], input=data, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise Failed("check the local Docker engine and container timeouts") from None
    if result.returncode:
        if args[:2] == ("start", "-ai"):
            raise Failed("check the loopback listeners and MCP exchange")
        if args[0] in ("ps", "rm"):
            raise Failed("could not confirm fixture cleanup, check the Docker engine")
        raise Failed("check Docker and both pinned local images")
    return result.stdout.strip()


def create(label, network, *args, capture_console=False):
    driver = "local" if capture_console else "none"
    value = docker("create", "--label", label, "--network", network, *ISOLATION, "--log-driver", driver, *args)
    if not re.fullmatch(b"[a-f0-9]{64}", value):
        raise Failed("expected one container ID")
    return value.decode("ascii")


def cleanup(label):
    query = ("ps", "-aq", "--no-trunc", "--filter", "label=" + label)
    ids = docker(*query).splitlines()
    if not ids:
        return
    if len(ids) != 1 or not re.fullmatch(b"[a-f0-9]{64}", ids[0]):
        raise Failed("unexpected container selection during cleanup")
    docker("rm", "-f", ids[0].decode("ascii"))
    if docker(*query):
        raise Failed("fixture container remains after cleanup")


def run(profile):
    probe = Path(__file__).with_name("workstation_probe.py").read_text(encoding="utf-8")
    secret = secrets.token_hex(32).encode("ascii")
    config = configuration(hashlib.sha256(secret).hexdigest(), profile)
    label = "workstation-check=" + secrets.token_hex(16)
    try:
        gateway = create(label + "-gateway", "none", GATEWAY, "-c", json.dumps(config))
        docker("start", gateway)
        client = create(label + "-probe", "container:" + gateway, "-i", PYTHON,
                        "python", "-IB", "-c", probe, json.dumps(profile))
        result = docker("start", "-ai", client, data=secret, timeout=45)
        state = docker("inspect", "--format", "{{.State.Status}}:{{.State.ExitCode}}", client)
        if result != b"passed" or state != b"exited:0":
            raise Failed("check the loopback listeners and MCP exchange")
    finally:
        try:
            cleanup(label + "-probe")
        finally:
            cleanup(label + "-gateway")


def main(argv=()):
    try:
        if len(argv) > 1 or (argv and argv[0].startswith("-")):
            raise Failed("supply at most one profile file")
        profile = workstation.load(argv[0]) if argv else workstation.preview(SAMPLE)
        run(profile)
    except Invalid as error:
        print("workstation:", error, file=sys.stderr)
        return 1
    except (OSError, ValueError, Failed) as error:
        print("workstation:", str(error) if isinstance(error, Failed) else "check the local fixture", file=sys.stderr)
        return 1
    print("workstation: two sessions, two read-only calls, one tool process")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
