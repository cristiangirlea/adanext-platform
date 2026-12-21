"""Print the gateway policies that put one MCP server under the access module's decision.

  python -m modules.access.admin.policy --backend NAME --route NAME

NAME is the server's AgentgatewayBackend and its HTTPRoute, both in `agentgateway-system`. The route
must lead to that backend only. The output is JSON for `kubectl apply -f`; nothing is changed here.
"""
import argparse
import json
import re
import sys


NAMESPACE = "agentgateway-system"
# Room for the prefix in a Kubernetes name.
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,52}[a-z0-9])?")
# The caller is the verified token's. The gateway's token check has already removed the token itself.
BODY = ('{{"server": "{server}", "company": has(jwt.company) ? string(jwt.company) : "", "subject": string(jwt.sub), '
        '"method": has(mcp.methodName) ? mcp.methodName : "", "tool": has(mcp.tool) ? mcp.tool.name : ""}}')
# Without an answer `extauthz` is absent, the rule fails to evaluate, and Require refuses. Adding a list
# fails for anything but a list: `in` alone would also find a map's key.
RULE = "extauthz.tools.all(t, t == string(t)) && mcp.tool.name in (extauthz.tools + [])"


def policy(name, target, spec):
    return {"apiVersion": "agentgateway.dev/v1alpha1", "kind": "AgentgatewayPolicy",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {"targetRefs": [target], **spec}}


def render(backend, route):
    for flag, name in (("--backend", backend), ("--route", route)):
        if not NAME.fullmatch(name):
            raise ValueError(f"{flag} {name!r}: expected a lowercase name of at most 54 letters, digits and dashes")
    ask = policy(f"tool-question-{route}", {"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": route}, {
        "traffic": {"extAuth": {
            "backendRef": {"name": "access", "namespace": "access", "kind": "Service", "port": 8080},
            "failureMode": "FailClosed",
            "http": {"path": '"/v1/decision"',
                     "addRequestHeaders": {":method": '"POST"', "content-type": '"application/json"'},
                     "body": BODY.format(server=backend),
                     "responseMetadata": {"tools": "json(response.body).tools"}}}}})
    enforce = policy(f"tool-rule-{backend}",
                     {"group": "agentgateway.dev", "kind": "AgentgatewayBackend", "name": backend},
                     {"backend": {"mcp": {"authorization": {
                         "action": "Require", "policy": {"matchExpressions": [RULE]}}}}})
    # The rule first: alone it refuses every tool, so no moment is open while both arrive.
    return {"apiVersion": "v1", "kind": "List", "items": [enforce, ask]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--backend", required=True, help="the server's AgentgatewayBackend; rules name it as server")
    parser.add_argument("--route", required=True, help="the HTTPRoute that leads to that backend only")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(render(args.backend, args.route), indent=2))
    except ValueError as error:
        print(f"policy: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
