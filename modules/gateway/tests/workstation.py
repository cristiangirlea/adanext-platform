"""Run a two-client MCP check in a disposable, offline Linux network namespace."""
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys


GATEWAY = ("cr.agentgateway.dev/agentgateway:v1.8.1@sha256:"
           "d6298255637ec9712b02287d7eb097dc419dd2093b0946567714b51838b9b695")
PYTHON = ("docker.io/library/python:3.12-slim@sha256:"
          "5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016")
ISOLATION = ("--pull", "never", "--platform", "linux/amd64", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--user", "65532:65532", "--memory", "256m", "--pids-limit", "128", "--cpus", "1",
             "--log-driver", "none")


class Failed(Exception):
    pass


def configuration(digest):
    return {
        "config": {"adminAddr": "127.0.0.1:15000", "statsAddr": "127.0.0.1:15020",
                   "readinessAddr": "127.0.0.1:15021",
                   "enableIpv6": False},
        "gateways": {"default": {"bindAddress": "127.0.0.1", "port": 18080}},
        "routes": [{
            "name": "inventory",
            "matches": [{"path": {"exact": "/inventory/mcp"}}],
            "policies": {"apiKey": {
                "mode": "strict", "keys": [{"keyHash": "sha256:" + digest}],
                "location": {"header": {"name": "Authorization", "prefix": "Bearer "}},
            }},
            "backends": [{"mcp": {
                "dnsRebindingProtection": True,
                "targets": [{"name": "inventory", "mcp": {"host": "http://127.0.0.1:18081/mcp"}}],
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


def create(label, network, *args):
    value = docker("create", "--label", label, "--network", network, *ISOLATION, *args)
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


def run():
    probe = Path(__file__).with_name("workstation_probe.py").read_text(encoding="utf-8")
    secret = secrets.token_hex(32).encode("ascii")
    config = configuration(hashlib.sha256(secret).hexdigest())
    label = "workstation-check=" + secrets.token_hex(16)
    try:
        gateway = create(label + "-gateway", "none", GATEWAY, "-c", json.dumps(config))
        docker("start", gateway)
        client = create(label + "-probe", "container:" + gateway, "-i", PYTHON, "python", "-IB", "-c", probe)
        result = docker("start", "-ai", client, data=secret, timeout=45)
        state = docker("inspect", "--format", "{{.State.Status}}:{{.State.ExitCode}}", client)
        if result != b"passed" or state != b"exited:0":
            raise Failed("check the loopback listeners and MCP exchange")
    finally:
        try:
            cleanup(label + "-probe")
        finally:
            cleanup(label + "-gateway")


def main():
    try:
        run()
    except (OSError, ValueError, Failed) as error:
        print("workstation:", str(error) if isinstance(error, Failed) else "check the local fixture", file=sys.stderr)
        return 1
    print("workstation: two sessions, two read-only calls, one tool process")
    return 0


if __name__ == "__main__":
    sys.exit(main())
