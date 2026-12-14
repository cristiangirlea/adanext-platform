"""Render an expiring MCP tool policy from a local Keycloak directory snapshot."""
import argparse
from datetime import datetime, timezone
import json
import re
import sys
import time

from modules.identity.admin import companies
from platformctl import permissions
from platformctl.common import Invalid


# Bound both the directory work of this local command and the size of the policy.
MAX_GROUPS = 100
MAX_SUBJECTS = 32
MAX_SUSPENSIONS = 32
MAX_BYTES = 100_000
SUBJECT = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
BACKEND = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def read(run, path, *options):
    try:
        return json.loads(run(["get", path, *options]))
    except (companies.Failed, ValueError):
        # Never pass administrator output or user attributes through to the terminal.
        raise Invalid("directory: Keycloak read failed, check the context, pod and administrator login") from None


def account(run, subject):
    url = f"users/{subject}"
    user = read(run, url, "--fields", "id,enabled,attributes(company)")
    if not isinstance(user, dict) or user.get("id") != subject or type(user.get("enabled")) is not bool:
        raise Invalid("directory: expected a matching user with an enabled flag")
    if not user["enabled"]:
        return None
    attrs = user.get("attributes")
    aliases = attrs.get("company") if isinstance(attrs, dict) else None
    if not isinstance(aliases, list) or len(aliases) != 1:
        raise Invalid("directory: expected one company per active account")
    tenant = permissions.company(aliases[0])
    rows = read(run, url + "/groups", "-q", f"max={MAX_GROUPS + 1}", "--fields", "id,path")
    count = read(run, url + "/groups/count")
    if (not isinstance(rows, list) or len(rows) > MAX_GROUPS or not isinstance(count, dict)
            or type(count.get("count")) is not int or count["count"] != len(rows)):
        raise Invalid(f"directory: expected a complete list of at most {MAX_GROUPS} groups")
    seen = set()
    paths = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in seen:
            raise Invalid("directory: expected distinct group IDs")
        seen.add(row["id"])
        paths.append(row.get("path"))
    return {"company": tenant, "subject": subject, "active": True, "groups": paths}


def snapshot(run, roster):
    permissions.table(roster, ("subjects", "suspended_companies"), "roster")
    subjects = permissions.items(roster["subjects"], "subjects")
    if (len(subjects) > MAX_SUBJECTS or any(not isinstance(s, str) or not SUBJECT.fullmatch(s) for s in subjects)
            or len(set(subjects)) != len(subjects)):
        raise Invalid(f"roster: expected at most {MAX_SUBJECTS} distinct lowercase user UUIDs")
    aliases = permissions.items(roster["suspended_companies"], "suspended_companies")
    if len(aliases) > MAX_SUSPENSIONS:
        raise Invalid(f"roster: expected at most {MAX_SUSPENSIONS} suspended companies")
    suspended = [permissions.company(c) for c in aliases]
    members = [member for s in subjects if (member := account(run, s)) is not None]
    return {"member": members, "suspended_companies": suspended}


def render(run, rules, roster, backend, valid_for, clock=time.time, *, started=None):
    if not BACKEND.fullmatch(backend):
        raise Invalid("backend: expected a DNS label")
    if not 30 <= valid_for <= 300:
        raise Invalid("--valid-for must be between 30 and 300 seconds")
    # Include the directory read in the lifetime. Never extend a stale grant on failure.
    expires = int(clock() if started is None else started) + valid_for
    deadline = datetime.fromtimestamp(expires, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    directory = snapshot(run, roster)
    policy = permissions.Policy(rules, lambda: directory)
    matches = []
    for member in directory["member"]:
        tenant, subject = member["company"], member["subject"]
        tools = policy.tools(tenant, subject, backend)
        if tools:
            matches.append(f'has(jwt.company) && jwt.company == "{tenant}" && jwt.sub == "{subject}"'
                           f' && request.startTime < timestamp("{deadline}") && mcp.tool.name in {json.dumps(tools)}')
    # Require is cumulative with other policies. One of the roster entries must match.
    expression = " || ".join(f"({match})" for match in matches) or "false"
    authorization = {"action": "Require", "policy": {"matchExpressions": [expression]}}
    obj = {"apiVersion": "agentgateway.dev/v1alpha1", "kind": "AgentgatewayPolicy",
           "metadata": {"name": f"directory-{backend}", "namespace": "agentgateway-system"},
           "spec": {"targetRefs": [{"group": "agentgateway.dev", "kind": "AgentgatewayBackend", "name": backend}],
                    "backend": {"mcp": {"authorization": authorization}}}}
    output = json.dumps(obj, indent=2)
    if len(output.encode()) > MAX_BYTES:
        raise Invalid("policy: too large for this local renderer")
    if clock() >= expires:
        raise Invalid("directory: snapshot expired during collection, refresh with a smaller roster")
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("policy", help="group rules used by platformctl permissions")
    parser.add_argument("--roster", required=True, help="TOML with subjects and suspended_companies")
    parser.add_argument("--backend", required=True, help="AgentgatewayBackend in agentgateway-system")
    parser.add_argument("--valid-for", required=True, type=int, help="snapshot lifetime in seconds (30 to 300)")
    parser.add_argument("--pod", required=True, help="Keycloak pod with a signed-in kcadm")
    parser.add_argument("--context", required=True, help="explicit local Kubernetes context")
    args = parser.parse_args(argv)
    try:
        if not args.context.strip() or not args.pod.strip():
            raise Invalid("supply a context and Keycloak pod")
        print(render(companies.kcadm(args.context, args.pod), permissions.read_file(args.policy),
                     permissions.read_file(args.roster), args.backend, args.valid_for))
    except Invalid as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
