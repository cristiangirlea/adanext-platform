"""Create or update the access module's read-only client in the identity module's `mcp` realm. A
platform administrator runs it once after creating the Secret, and again after changing the secret;
it changes nothing that already matches. It works through Keycloak's own kcadm.sh in a Keycloak pod,
signed in as the identity module's README shows.

  apply   create or update the client `access-directory`: confidential, its own service account and
          no other sign-in, and one right, to view the realm's users and groups. Its secret is copied
          from the Secret `access-directory` (key `client-secret`) in namespace `access` through
          kcadm.sh's stdin; it is never printed, and is removed from any error shown.
  check   read-only: the client is as `apply` leaves it, and its secret matches the Secret.

  python -m modules.access.admin.client --pod POD [--context NAME] apply
"""
import argparse
import base64
import json
import re
import subprocess
import sys

from modules.identity.admin import companies
from modules.identity.admin.companies import Failed, get, same


CLIENT = "access-directory"
MANAGER = "realm-management"
RIGHTS = {"view-users"}
# What `view-users` brings along.
IMPLIED = {"view-users", "query-users", "query-groups"}
# The admin API checks the second scope; the realm gives new clients others.
SCOPES = {"basic", "kc-admin-api"}
SECRET_TEXT = re.compile(r"[A-Za-z0-9._~+/=-]{32,}")
WANTED = {
    "clientId": CLIENT, "name": "Access directory",
    "description": "Reads users and groups for tool access decisions (the access module).",
    "enabled": True, "protocol": "openid-connect", "publicClient": False,
    "clientAuthenticatorType": "client-secret", "serviceAccountsEnabled": True,
    "standardFlowEnabled": False, "implicitFlowEnabled": False, "directAccessGrantsEnabled": False,
    "bearerOnly": False, "redirectUris": [], "webOrigins": [], "fullScopeAllowed": False,
    "attributes": {"standard.token.exchange.enabled": "false",
                   "oauth2.device.authorization.grant.enabled": "false", "oidc.ciba.grant.enabled": "false"},
}
# The realm has no default `roles` scope, so this client carries its own right in its token.
MAPPER = {"name": "directory-rights", "protocol": "openid-connect",
          "protocolMapper": "oidc-usermodel-client-role-mapper",
          "config": {"usermodel.clientRoleMapping.clientId": MANAGER, "multivalued": "true",
                     "claim.name": "resource_access.realm-management.roles", "jsonType.label": "String",
                     "access.token.claim": "true", "id.token.claim": "false", "userinfo.token.claim": "false",
                     "introspection.token.claim": "false"}}


def read_secret(context):
    command = ["kubectl"] + (["--context", context] if context else [])
    command += ["-n", "access", "get", "secret", CLIENT, "-o", "json"]
    try:
        result = subprocess.run(command, capture_output=True, timeout=60)
        if result.returncode:
            raise Failed(f"Secret {CLIENT} in namespace access: cannot be read; create it first (README.md)")
        text = base64.b64decode(json.loads(result.stdout)["data"]["client-secret"], validate=True).decode("ascii")
    except (OSError, subprocess.TimeoutExpired):
        raise Failed("kubectl get secret: no answer") from None
    except (ValueError, KeyError, TypeError):
        raise Failed(f"Secret {CLIENT}: key client-secret is not readable text") from None
    # Characters JSON never escapes, so redact() finds the secret wherever an error echoes it.
    if not SECRET_TEXT.fullmatch(text):
        raise Failed(f"Secret {CLIENT}: client-secret must be at least 32 letters, digits or . _ ~ + / = - (README.md)")
    return text


def one(run, client_id):
    found = [c for c in get(run, "clients", (f"clientId={client_id}",)) if c.get("clientId") == client_id]
    return found[0] if found else None


def rights(run, cid):
    """The service account's id, and every right it was given on any client or the realm."""
    user = get(run, f"clients/{cid}/service-account-user")["id"]
    held = get(run, f"users/{user}/role-mappings")
    clients = held.get("clientMappings") or {}
    names = {(client, r["name"]) for client, m in clients.items() for r in m.get("mappings", [])}
    # A realm gives every account its default roles; they open nothing in the admin API.
    names |= {("realm", r["name"]) for r in held.get("realmMappings") or []
              if r["name"] != f"default-roles-{companies.REALM}"}
    return user, names


def problems(run, secret):
    client, manager = one(run, CLIENT), one(run, MANAGER)
    if client is None or manager is None:
        return [f"no client {CLIENT if client is None else MANAGER} in realm {companies.REALM}"]
    cid = client["id"]
    out = [f"{key} is not as wanted" for key, value in WANTED.items() if not same(client.get(key), value)]
    current = {s["name"] for s in get(run, f"clients/{cid}/default-client-scopes")}
    if current != SCOPES or get(run, f"clients/{cid}/optional-client-scopes"):
        out.append("its client scopes must be basic and kc-admin-api only")
    present = get(run, f"clients/{cid}/protocol-mappers/models")
    if len(present) != 1 or not same(present[0], MAPPER):
        out.append(f"its only mapper must be {MAPPER['name']}")
    if get(run, f"clients/{cid}/client-secret").get("value") != secret:
        out.append(f"its secret differs from the Secret {CLIENT}")
    _, held = rights(run, cid)
    if held != {(MANAGER, r) for r in RIGHTS}:
        out.append("its service account must hold view-users and nothing else")
    # A mapper only repeats rights the client's scope lets through.
    scoped = {r["name"] for r in get(run, f"clients/{cid}/scope-mappings/clients/{manager['id']}")}
    if not RIGHTS <= scoped <= IMPLIED:
        out.append("its role scope must be view-users only")
    return out


def apply(run, say, secret):
    manager = one(run, MANAGER)
    if manager is None:
        raise Failed(f"no client {MANAGER} in realm {companies.REALM}")
    client = one(run, CLIENT)
    if client is None:
        run(["create", "clients", "-f", "-"], dict(WANTED, secret=secret, defaultClientScopes=sorted(SCOPES),
                                                    optionalClientScopes=[], protocolMappers=[MAPPER]))
        client = one(run, CLIENT)
        if client is None:
            raise Failed(f"client {CLIENT}: not found after creating it")
        say(f"client {CLIENT}: created")
    elif problems(run, secret):
        attributes = dict(client.get("attributes") or {}, **WANTED["attributes"])
        run(["update", f"clients/{client['id']}", "-f", "-"],
            {**client, **WANTED, "attributes": attributes, "secret": secret})
        say(f"client {CLIENT}: settings and secret set")
    cid = client["id"]
    for kind in ("default-client-scopes", "optional-client-scopes"):
        for scope in get(run, f"clients/{cid}/{kind}"):
            if kind != "default-client-scopes" or scope["name"] not in SCOPES:
                run(["delete", f"clients/{cid}/{kind}/{scope['id']}"])
    have = {s["name"] for s in get(run, f"clients/{cid}/default-client-scopes")}
    for scope in get(run, "client-scopes"):
        if scope["name"] in SCOPES - have:
            run(["update", f"clients/{cid}/default-client-scopes/{scope['id']}"])
    present = get(run, f"clients/{cid}/protocol-mappers/models")
    if len(present) != 1 or not same(present[0], MAPPER):
        for mapper in present:
            run(["delete", f"clients/{cid}/protocol-mappers/models/{mapper['id']}"])
        run(["create", f"clients/{cid}/protocol-mappers/models", "-f", "-"], MAPPER)
    roles = [{"id": r["id"], "name": r["name"]} for r in get(run, f"clients/{manager['id']}/roles")
             if r["name"] in RIGHTS]
    if {r["name"] for r in roles} != RIGHTS:
        raise Failed(f"client {MANAGER}: no role view-users")
    user, held = rights(run, cid)
    # Taking away a right someone added by hand is that person's decision, so it is reported below.
    if (MANAGER, "view-users") not in held:
        run(["create", f"users/{user}/role-mappings/clients/{manager['id']}", "-f", "-"], roles)
        say(f"client {CLIENT}: may view users")
    scoped = {r["name"] for r in get(run, f"clients/{cid}/scope-mappings/clients/{manager['id']}")}
    if not RIGHTS <= scoped:
        run(["create", f"clients/{cid}/scope-mappings/clients/{manager['id']}", "-f", "-"], roles)
    left = problems(run, secret)
    if left:
        raise Failed(f"client {CLIENT}: " + "; ".join(left))
    say(f"client {CLIENT}: as wanted")


def main(argv=None, run=None, read=read_secret):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--pod", required=True, help="a Keycloak pod you signed in to with kcadm.sh")
    parser.add_argument("--context", help="kubectl context (default: the current one)")
    parser.add_argument("command", choices=("apply", "check"))
    args = parser.parse_args(argv)
    run = run or companies.kcadm(args.context, args.pod)
    secret = ""
    try:
        secret = read(args.context)
        if args.command == "apply":
            apply(run, print, secret)
            return 0
        left = problems(run, secret)
        for problem in left:
            print(f"client {CLIENT}: {problem}", file=sys.stderr)
        if not left:
            print(f"client {CLIENT}: as wanted")
        return 1 if left else 0
    except Failed as error:
        text = str(error).replace(secret, "[the client secret]") if secret else str(error)
        print(f"client: {text[:2000]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
