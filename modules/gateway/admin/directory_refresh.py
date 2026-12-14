"""Refresh an existing local directory policy for a bounded number of cycles."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from modules.gateway.admin import directory_policy as directory
from modules.identity.admin import companies
from platformctl import permissions
from platformctl.common import Invalid


RESOURCE = "agentgatewaypolicies.agentgateway.dev"
NAMESPACE = "agentgateway-system"
CONTROLLER = "agentgateway.dev/agentgateway"
GATEWAY = {"group": "gateway.networking.k8s.io", "kind": "Gateway",
           "name": "agentgateway-proxy", "namespace": NAMESPACE}
EXPRESSION = "/spec/backend/mcp/authorization/policy/matchExpressions"
COMMAND_TIMEOUT = 30
MAX_CYCLES = 100


def invoke(command, stage):
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=COMMAND_TIMEOUT, check=True)
        return result.stdout.decode("utf-8")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise Invalid(f"refresh: {stage} failed, check the selected identity and connection") from None


def reader(args):
    def get(options):
        return invoke([args.kcadm, *options, "-r", companies.REALM, "--config", args.reader_config],
                      "Keycloak read")
    return get


def cluster(args, operation, *extra):
    target = "directory-" + args.backend
    command = ["kubectl", "--context", args.context, "-n", NAMESPACE, operation,
               RESOURCE, target, "-o", "json", *extra]
    try:
        return json.loads(invoke(command, f"policy {operation}"))
    except ValueError:
        raise Invalid("refresh: expected a JSON policy response") from None


def policy_info(obj, backend):
    """Validate the policy identity and its single target, including patch responses."""
    target = {"group": "agentgateway.dev", "kind": "AgentgatewayBackend", "name": backend}
    try:
        meta = obj["metadata"]
        spec = obj["spec"]
        auth = spec["backend"]["mcp"]["authorization"]
        expressions = auth["policy"]["matchExpressions"]
        uid, version, generation = meta["uid"], meta["resourceVersion"], meta["generation"]
        if (obj["kind"] != "AgentgatewayPolicy" or obj["apiVersion"] != "agentgateway.dev/v1alpha1"
                or meta["name"] != "directory-" + backend or meta["namespace"] != NAMESPACE
                or meta.get("deletionTimestamp") or type(generation) is not int or generation < 1
                or not all(isinstance(s, str) and s for s in (uid, version))
                or spec["targetRefs"] != [target] or spec.get("targetSelectors")
                or auth["action"] != "Require"
                or not isinstance(expressions, list) or len(expressions) != 1
                or not isinstance(expressions[0], str)):
            raise Invalid("refresh: expected the installed single-backend Require policy")
        return uid, version, generation, expressions
    except (KeyError, TypeError, AttributeError):
        raise Invalid("refresh: incomplete policy, check the installed resource") from None


def check_attachment(obj, generation):
    try:
        ancestors = obj["status"]["ancestors"]
        if not isinstance(ancestors, list):
            raise Invalid("refresh: policy has no attachment")
        ancestor, = [a for a in ancestors if a.get("controllerName") == CONTROLLER
                     and a.get("ancestorRef") == GATEWAY]
        for name in ("Accepted", "Attached"):
            condition, = [c for c in ancestor["conditions"] if c["type"] == name]
            if (condition["status"] != "True" or type(condition.get("observedGeneration")) is not int
                    or condition["observedGeneration"] != generation):
                raise Invalid("refresh: wait for the current policy to be accepted and attached")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Invalid("refresh: expected a complete policy with attachment status") from None


def cycle(args, identity):
    current = cluster(args, "get")
    uid, version, generation, _ = policy_info(current, args.backend)
    check_attachment(current, generation)
    if identity is not None and identity != (uid, generation):
        raise Invalid("refresh: policy changed between cycles, check the installation")
    started = int(time.time())
    deadline = started + args.valid_for
    try:
        rules = permissions.read_file(args.policy)
        roster = permissions.read_file(args.roster)
        if time.time() >= deadline:
            raise Invalid("refresh: snapshot expired during file reads")
        rendered = directory.render(reader(args), rules, roster, args.backend, args.valid_for,
                                    clock=time.time, started=started)
    except Invalid:
        raise Invalid("refresh: check rules, roster, Keycloak reader and snapshot lifetime") from None
    auth = json.loads(rendered)["spec"]["backend"]["mcp"]["authorization"]
    expressions = auth["policy"]["matchExpressions"]
    patch = [{"op": "test", "path": "/metadata/uid", "value": uid},
             {"op": "test", "path": "/metadata/resourceVersion", "value": version},
             {"op": "replace", "path": EXPRESSION, "value": expressions}]
    # Keep directory values out of the process list and kubectl diagnostics.
    try:
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "policy.json"
            path.write_text(json.dumps(patch), encoding="utf-8")
            if time.time() >= deadline:
                raise Invalid("refresh: snapshot expired before submission")
            result = cluster(args, "patch", "--type=json", "--patch-file", str(path))
    except OSError:
        raise Invalid("refresh: could not handle the temporary policy file") from None
    if time.time() >= deadline:
        raise Invalid("refresh: snapshot expired during submission, the patch may have applied")
    new_uid, _, updated, actual = policy_info(result, args.backend)
    if updated < generation or new_uid != uid or actual != expressions:
        raise Invalid("refresh: policy update did not match the requested change")
    return uid, updated


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("policy", help="group rules in TOML")
    parser.add_argument("--roster", required=True, help="directory roster in TOML")
    parser.add_argument("--backend", required=True, help="backend with a preinstalled directory policy")
    parser.add_argument("--context", required=True, help="restricted local Kubernetes context")
    parser.add_argument("--kcadm", required=True, help="local Keycloak CLI executable")
    parser.add_argument("--reader-config", required=True, help="signed-in read-only Keycloak CLI configuration")
    parser.add_argument("--valid-for", required=True, type=int, help="policy lifetime in seconds")
    parser.add_argument("--every", required=True, type=int, help="seconds between cycle starts")
    parser.add_argument("--cycles", required=True, type=int, help="maximum number of updates")
    args = parser.parse_args(argv)
    try:
        if not directory.BACKEND.fullmatch(args.backend):
            raise Invalid("refresh: expected a backend DNS label")
        if not all(x.strip() for x in (args.context, args.kcadm, args.reader_config)):
            raise Invalid("refresh: provide a context, Keycloak CLI and reader configuration")
        if not 1 <= args.cycles <= MAX_CYCLES:
            raise Invalid(f"refresh: use 1 to {MAX_CYCLES} cycles")
        if not 30 <= args.valid_for <= 300 or not 5 <= args.every <= args.valid_for // 2:
            raise Invalid("refresh: use a 30 to 300 second lifetime and an interval from 5 seconds to half the lifetime")
        identity = None
        for index in range(args.cycles):
            started = time.monotonic()
            identity = cycle(args, identity)
            if index + 1 < args.cycles:
                time.sleep(max(0, args.every - (time.monotonic() - started)))
    except Invalid as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"Submitted {args.cycles} policy updates. Verify attachment and rollout on the gateway.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
