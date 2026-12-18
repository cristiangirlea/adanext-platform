"""Verify isolated MCP audit delivery. Never target a running service or installed client."""
from contextlib import ExitStack
import json
from pathlib import Path
import secrets
import subprocess
import sys
import time

from modules.gateway.tests import workstation as fixture
from modules.telemetry.admin import mcp_audit as audit


COLLECTOR = ("otel/opentelemetry-collector-k8s:0.166.0@sha256:"
             "63bcccd12e33bc33eccd8b2d207463c983fd1b452c7c6f02d6cb9758c5d553b7")
ISSUER = "https://identity.example.invalid/realms/test"
ACTORS = {"north": "00000000-0000-0000-0000-000000000001",
          "south": "00000000-0000-0000-0000-000000000002"}
CONFIG = {
    "receivers": {"otlp": {"protocols": {"grpc": {"endpoint": "127.0.0.1:14317"}}}},
    "exporters": {"otlp_http": {"endpoint": "http://127.0.0.1:18333", "encoding": "json", "compression": "none"}},
    "service": {"pipelines": {"logs": {"receivers": ["otlp"], "exporters": ["otlp_http"]}}},
}


def settings():
    import jwt
    from modules.gateway.tests.workload_tokens import signing_key

    private, public = signing_key("test")
    audience = "inventory"
    now = int(time.time())
    tokens = [jwt.encode({"iss": ISSUER, "aud": audience, "sub": subject, "company": company,
                          "iat": now, "exp": now + 120}, private, algorithm="RS256", headers={"kid": "test"})
              for company, subject in ACTORS.items()]
    config = fixture.configuration("0" * 64, fixture.workstation.preview(fixture.SAMPLE))
    provider = {"issuer": ISSUER, "audiences": [audience], "jwks": json.dumps({"keys": [public]})}
    config["routes"][0]["policies"] = {"jwtAuth": {"mode": "strict", "providers": [provider]}}
    config["frontendPolicies"] = {"accessLog": audit.access_log(14317)}
    return config, json.dumps(tokens).encode()


def check(exports, console):
    # The gateway may report its logging configuration at startup. Inspect request lines.
    rows = [line for line in console.splitlines() if b"request" in line]
    private = [b"sample-invalid", b"sample-failure", b":blue", b"sample-argument"]
    console_only = [s.encode() for s in ACTORS.values()]
    if sum(b"tools/call" in row for row in rows) != 3 or any(
            field in console for field in private + console_only) or any(b"mcp.session.id" in row for row in rows):
        raise fixture.Failed("check console fields")
    observed = []
    for raw in exports:
        export = raw.encode()
        batches = audit.prepare(export, issuer=ISSUER, companies=set(ACTORS))
        if any(field in export for field in private):
            raise fixture.Failed("check export content")
        for resource in json.loads(raw)["resourceLogs"]:
            for scope in resource["scopeLogs"]:
                for record in scope["logRecords"]:
                    if {p["key"] for p in record["attributes"]}.intersection(
                            {"mcp.session.id", "agentgateway.user", "jwt.sub", "url.query", "mcp.error.message"}):
                        raise fixture.Failed("check export fields")
        for batch in batches:
            if any(field in batch.data for field in private):
                raise fixture.Failed("check batch content")
            if not audit.verify(batch.data, company=batch.company, issuer=ISSUER, receipt=batch.receipt):
                raise fixture.Failed("check receipt")
            for event in json.loads(batch.data)["calls"]:
                observed.append((batch.company, event["subject"], event["target"], event["tool"], event["outcome"]))
    expected = [(company, ACTORS[company], "inventory", "lookup", outcome)
                for company, outcome in (("north", "success"), ("south", "tool_error"), ("north", "protocol_error"))]
    if sorted(observed) != sorted(expected):
        raise fixture.Failed("check call outcomes")


def run():
    config, tokens = settings()
    program = Path(__file__).with_name("audit_probe.py").read_text(encoding="utf-8")
    helper = Path(fixture.__file__).resolve().with_name("workstation_probe.py")
    label = "workstation-check=" + secrets.token_hex(16)
    with ExitStack() as cleanup:
        cleanup.callback(fixture.cleanup, label + "-gateway")
        gateway = fixture.create(label + "-gateway", "none", fixture.GATEWAY, "-c", json.dumps(config),
                                 capture_console=True)
        fixture.docker("start", gateway)
        network = "container:" + gateway
        cleanup.callback(fixture.cleanup, label + "-collector")
        collector = fixture.create(label + "-collector", network, COLLECTOR, "--config=yaml:" + json.dumps(CONFIG))
        fixture.docker("start", collector)
        cleanup.callback(fixture.cleanup, label + "-probe")
        probe = fixture.create(label + "-probe", network, "-i", "--mount",
                               f"type=bind,src={helper},dst=/fixture/workstation_probe.py,readonly",
                               fixture.PYTHON, "python", "-IB", "-c", program)
        result = fixture.docker("start", "-ai", probe, data=tokens, timeout=45)
        if fixture.docker("inspect", "--format", "{{.State.Status}}:{{.State.ExitCode}}", probe) != b"exited:0":
            raise fixture.Failed("check probe exit")
        logs = subprocess.run(["docker", "logs", gateway], capture_output=True, timeout=20, check=True)
        check(json.loads(result), logs.stdout + b"\n" + logs.stderr)


def main():
    try:
        run()
    except ImportError:
        print("audit: install the optional workload verification packages", file=sys.stderr)
        return 1
    except Exception:
        print("audit: check the fixture, cached images, export and container cleanup", file=sys.stderr)
        return 1
    print("audit: two companies, three calls, three expected outcomes and matching receipts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
