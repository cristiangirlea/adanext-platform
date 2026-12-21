"""Check the rendered policies and the service against the pinned gateway, in a disposable offline
network. Synthetic identities only; never a running installation.

  python -m modules.access.tests.gateway_check
"""
from contextlib import ExitStack
import copy
import json
from pathlib import Path
import secrets
import sys
import time

from modules.access.admin import policy
from modules.gateway.tests import workstation as fixture
from tests import rendered


ISSUER = "https://identity.example.invalid/realms/test"
CALLERS = {"allowed": ("north", "u-allowed"), "denied": ("north", "u-denied"), "other": ("south", "u-allowed"),
           "bare": (None, "u-allowed")}
SERVER = Path(__file__).resolve().parents[2] / "mcp-test" / "profiles" / "local"


def approval():
    """The platform's own rule for tools that need a fresh sign-in, for the fixture's tool."""
    made = rendered.find(rendered.render(str(SERVER)), "AgentgatewayPolicy", "mcp-test-approval", policy.NAMESPACE)
    expression = made["spec"]["backend"]["mcp"]["guardrails"]["processors"][0]["expression"]
    condition = expression["condition"].replace("${PLATFORM_APPROVAL_MAX_AGE}", "60")
    if '["get-env"]' not in condition:
        raise fixture.Failed("the approval rule no longer names get-env")
    return {"kind": "expression", "methods": {"tools/call": "request"}, "reject": "sign in again",
            "condition": condition.replace('["get-env"]', '["lookup"]')}


def configuration():
    import jwt
    from modules.gateway.tests.workload_tokens import signing_key

    private, public = signing_key("test")
    now = int(time.time())

    def token(company, subject, **more):
        claims = {"iss": ISSUER, "aud": "inventory", "sub": subject, "iat": now, "exp": now + 300} | more
        return jwt.encode(claims | ({"company": company} if company else {}), private, algorithm="RS256",
                          headers={"kid": "test"})

    config = fixture.configuration("0" * 64, fixture.workstation.preview(fixture.SAMPLE))
    enforce, ask = policy.render("inventory", "inventory")["items"]
    http = ask["spec"]["traffic"]["extAuth"]["http"]
    route = config["routes"][0]
    # The probe always sends a token, and its tool server refuses one.
    route["policies"] = {"requestHeaderModifier": {"remove": ["authorization"]}}
    plain = copy.deepcopy(route) | {"name": "plain", "matches": [{"path": {"exact": "/plain/mcp"}}]}
    config["routes"].append(plain)
    route["matches"].append({"path": {"pathPrefix": "/.well-known/oauth-protected-resource"}})
    route["policies"] = {
        "mcpAuthentication": {"mode": "strict", "issuer": ISSUER, "audiences": ["inventory"],
                              "jwks": json.dumps({"keys": [public]}),
                              "resourceMetadata": {"resource": "https://mcp.example.invalid/mcp",
                                                   "scopesSupported": ["mcp"]}},
        # Asks for the caller's token, as the Kubernetes policy does by default: the probe shows it is gone.
        "extAuthz": {"host": "127.0.0.1:18090", "failureMode": "deny",
                      "includeRequestHeaders": ["authorization", "accept"], "protocol": {"http": {
            "path": http["path"], "addRequestHeaders": http["addRequestHeaders"], "body": http["body"],
            "metadata": http["responseMetadata"]}}}}
    rules = enforce["spec"]["backend"]["mcp"]["authorization"]["policy"]["matchExpressions"]
    route["backends"][0]["policies"] = {"mcpAuthorization": {"rules": [{"require": r} for r in rules]}}
    marked = copy.deepcopy(route) | {"name": "marked", "matches": [{"path": {"exact": "/marked/mcp"}}]}
    marked["backends"][0]["policies"]["mcpGuardrails"] = {"processors": [approval()]}
    config["routes"].append(marked)
    return config, {name: token(*caller) for name, caller in CALLERS.items()} | {
        "allowed fresh": token(*CALLERS["allowed"], auth_time=now),
        "allowed old": token(*CALLERS["allowed"], auth_time=now - 600),
        "denied fresh": token(*CALLERS["denied"], auth_time=now)}


def run():
    config, tokens = configuration()
    here = Path(__file__).resolve()
    files = {here.parents[1] / "base" / "access.py": "access.py",
             here.parents[1] / "base" / "trail.py": "trail.py",
             Path(fixture.__file__).resolve().with_name("workstation_probe.py"): "workstation_probe.py"}
    mounts = [a for path, name in files.items()
              for a in ("--mount", f"type=bind,src={path},dst=/fixture/{name},readonly")]
    label = "access-check=" + secrets.token_hex(16)
    with ExitStack() as stack:
        stack.callback(fixture.cleanup, label + "-gateway")
        gateway = fixture.create(label + "-gateway", "none", fixture.GATEWAY, "-c", json.dumps(config))
        fixture.docker("start", gateway)
        stack.callback(fixture.cleanup, label + "-probe")
        program = here.with_name("gateway_probe.py").read_text(encoding="utf-8")
        probe = fixture.create(label + "-probe", "container:" + gateway, "-i", "--tmpfs",
                               "/work:rw,noexec,nosuid,size=1m,uid=65532,mode=0700", *mounts,
                               fixture.PYTHON, "python", "-IB", "-c", program)
        result = fixture.docker("start", "-ai", probe, data=json.dumps(tokens).encode(), timeout=60)
        report = json.loads(result)
        for failure in report["failed"]:
            print("access:", failure, file=sys.stderr)
        if report["failed"] or not report["passed"]:
            raise fixture.Failed("the gateway did not hold the decision")
        return report["passed"]


def main():
    try:
        passed = run()
    except ImportError:
        print("access: install the optional workload verification packages", file=sys.stderr)
        return 1
    except (fixture.Failed, OSError, ValueError) as error:
        print("access:", error if isinstance(error, fixture.Failed) else "check the fixture", file=sys.stderr)
        return 1
    print(f"access: {passed} gateway checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
