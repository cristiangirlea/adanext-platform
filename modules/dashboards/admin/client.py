"""Create or update Grafana's client in the identity module's `mcp` realm (docs/decisions/0014). A
platform administrator runs it once after installing the dashboards module, and again after
changing the client's secret; it changes nothing that already matches. It works through Keycloak's
own kcadm.sh in a Keycloak pod (kubectl exec), signed in as the identity module's README shows.

  apply   create or update the client `grafana`: confidential, authorization code with PKCE, its
          redirect and sign-out addresses exact, no other flow; its roles `viewer` and `editor`;
          its claims (username, email, name, the user's `company` and the roles in
          `grafana_roles`) in the ID token and user info only, and no client scope but `basic`
          (the gateway's audience never reaches Grafana's tokens). Its secret is copied from the
          Secret `grafana` (key `client-secret`) in namespace `dashboards`, through kcadm.sh's
          stdin; it is never printed, and is removed from any error shown.
  check   read-only: the client is as `apply` leaves it, and its secret matches the Secret.

Usage:
  python modules/dashboards/admin/client.py --pod POD [--context NAME] [--domain DOMAIN] apply
  python modules/dashboards/admin/client.py --pod POD check

The domain comes from --domain, else PLATFORM_DOMAIN, else cluster.domain in
config/platform.local.toml.
"""
import argparse
import base64
import binascii
import json
import os
import re
import subprocess
import sys
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
KCADM = "/opt/keycloak/bin/kcadm.sh"
REALM = "mcp"
CLIENT = "grafana"
ROLES = {
    "viewer": "Sees the platform's dashboards.",
    "editor": "Sees the dashboards and explores the stores' data.",
}
# The shortest client secret accepted: 32 characters of `openssl rand -hex 16` or more.
MIN_SECRET = 32
SECRET_TEXT = re.compile(r"[A-Za-z0-9._~+/=-]{%d,}" % MIN_SECRET)


class Failed(Exception):
    pass


def domain_from(args):
    if args.domain:
        return args.domain
    if os.environ.get("PLATFORM_DOMAIN"):
        return os.environ["PLATFORM_DOMAIN"]
    path = os.path.join(ROOT, "config", "platform.local.toml")
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)["cluster"]["domain"]
    except (OSError, KeyError, tomllib.TOMLDecodeError) as e:
        raise Failed(f"no domain: pass --domain, set PLATFORM_DOMAIN, or set cluster.domain in {path} ({e})")


def kubectl(context):
    return ["kubectl"] + (["--context", context] if context else [])


def kcadm(context, pod):
    """run(args, body=None) -> stdout of kcadm.sh in `pod`; `body` goes to its stdin as JSON."""
    def run(args, body=None):
        cmd = (kubectl(context) + ["-n", "keycloak", "exec", "-i", pod, "-c", "keycloak", "--", KCADM]
               + args + ["-r", REALM, "--config", "/tmp/kcadm.config"])
        try:
            r = subprocess.run(cmd, input=json.dumps(body) if body is not None else "",
                               capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failed(f"kcadm.sh {args[0]} {args[1]}: {e}")
        if r.returncode != 0:
            # The command line holds no secret: it travels on stdin.
            raise Failed(f"kcadm.sh {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
        return r.stdout
    return run


def secret_reader(context):
    """read() -> the client secret from the Secret `grafana`, never printed."""
    def read():
        cmd = kubectl(context) + ["-n", "dashboards", "get", "secret", CLIENT, "-o", "json"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failed(f"kubectl get secret {CLIENT}: {e}")
        if r.returncode != 0:
            raise Failed(f"Secret {CLIENT} in namespace dashboards: {r.stderr.strip()}; create it first (README.md)")
        try:
            value = json.loads(r.stdout).get("data", {}).get("client-secret")
            text = base64.b64decode(value or "", validate=True).decode("utf-8") if value else ""
        except (ValueError, binascii.Error, UnicodeDecodeError):
            raise Failed(f"Secret {CLIENT}: key client-secret is not readable text")
        # Only characters JSON never escapes, so an error that echoes a request shows the secret as
        # itself, and redact() removes it.
        if not SECRET_TEXT.fullmatch(text):
            raise Failed(f"Secret {CLIENT}: key client-secret must be at least {MIN_SECRET} characters of "
                         "letters, digits and . _ ~ + / = -, with no spaces or line breaks (README.md)")
        return text
    return read


def get(run, path, query=()):
    args = ["get", path]
    for q in query:
        args += ["-q", q]
    try:
        return json.loads(run(args))
    except ValueError:
        raise Failed(f"kcadm.sh get {path}: not JSON")


def mapper(name, kind, config):
    return {"name": name, "protocol": "openid-connect", "protocolMapper": kind,
            "config": dict(config, **{"id.token.claim": "true", "userinfo.token.claim": "true",
                                      "access.token.claim": "false",
                                      "introspection.token.claim": "false"})}


MAPPERS = [
    mapper("username", "oidc-usermodel-attribute-mapper",
           {"user.attribute": "username", "claim.name": "preferred_username", "jsonType.label": "String"}),
    mapper("email", "oidc-usermodel-attribute-mapper",
           {"user.attribute": "email", "claim.name": "email", "jsonType.label": "String"}),
    mapper("name", "oidc-full-name-mapper", {}),
    # A company's user has one (the identity module sets it on every sign-in through a company's
    # provider); Grafana refuses any user who has.
    mapper("company", "oidc-usermodel-attribute-mapper",
           {"user.attribute": "company", "claim.name": "company", "jsonType.label": "String"}),
    mapper("roles", "oidc-usermodel-client-role-mapper",
           {"usermodel.clientRoleMapping.clientId": CLIENT, "claim.name": "grafana_roles",
            "jsonType.label": "String", "multivalued": "true"}),
]


def wanted(domain):
    """The client's settings, apart from its secret, roles and mappers."""
    base = f"https://grafana.{domain}"
    return {
        "clientId": CLIENT,
        "name": "Dashboards",
        "description": "Grafana, for the platform's operators (the dashboards module).",
        "enabled": True,
        "protocol": "openid-connect",
        "publicClient": False,
        "clientAuthenticatorType": "client-secret",
        "standardFlowEnabled": True,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
        "bearerOnly": False,
        "redirectUris": [f"{base}/login/generic_oauth"],
        # Grafana exchanges the code itself; no browser calls Keycloak's API for it.
        "webOrigins": [],
        # Tokens carry only this client's roles.
        "fullScopeAllowed": False,
        # Only the authorization code: no token exchange, device or backchannel grant.
        "attributes": {"pkce.code.challenge.method": "S256",
                       "post.logout.redirect.uris": f"{base}/login",
                       "standard.token.exchange.enabled": "false",
                       "oauth2.device.authorization.grant.enabled": "false",
                       "oidc.ciba.grant.enabled": "false"},
    }


def same(current, want):
    """Whether `current` holds every field of `want` (nested dicts compared the same way)."""
    if isinstance(want, dict):
        return isinstance(current, dict) and all(same(current.get(k), v) for k, v in want.items())
    return current == want


def find(run):
    found = get(run, "clients", (f"clientId={CLIENT}",))
    found = [c for c in found if c.get("clientId") == CLIENT] if isinstance(found, list) else None
    if found is None:
        raise Failed("kcadm.sh get clients: not a list")
    return found[0] if found else None


def secret_of(run, cid):
    """The client's secret in Keycloak, compared and never printed."""
    current = get(run, f"clients/{cid}/client-secret")
    return current.get("value") if isinstance(current, dict) else None


def scopes(run, cid):
    """The client's default and optional client scope names."""
    return tuple([s.get("name") for s in get(run, f"clients/{cid}/{kind}")]
                 for kind in ("default-client-scopes", "optional-client-scopes"))


def merged(client, want):
    """The client with `want` over it, attributes merged key by key: an update never clears a field
    or an attribute this tool does not manage."""
    out = dict(client, **want)
    out["attributes"] = dict(client.get("attributes") or {}, **want["attributes"])
    return out


def problems(run, domain, secret):
    """What differs from what `apply` leaves, as sentences; empty when it all matches."""
    client = find(run)
    if client is None:
        return [f"no client {CLIENT} in realm {REALM}"]
    out = []
    want = wanted(domain)
    for key, value in want.items():
        if not same(client.get(key), value):
            out.append(f"client {CLIENT}: {key} is not as wanted")
    cid = client["id"]
    default, optional = scopes(run, cid)
    if default != ["basic"] or optional:
        out.append(f"client {CLIENT}: its client scopes must be basic (default) alone; it has "
                   f"default {sorted(map(str, default))}, optional {sorted(map(str, optional))}")
    roles = {r.get("name") for r in get(run, f"clients/{cid}/roles")}
    if not set(ROLES) <= roles:
        out.append(f"client {CLIENT}: missing roles {', '.join(sorted(set(ROLES) - roles))}")
    present = get(run, f"clients/{cid}/protocol-mappers/models")
    names = [m.get("name") for m in present]
    for m in MAPPERS:
        mine = [p for p in present if p.get("name") == m["name"]]
        if len(mine) != 1 or not same(mine[0], m):
            out.append(f"client {CLIENT}: mapper {m['name']} is not as wanted")
    strays = sorted({str(n) for n in names if n not in {m["name"] for m in MAPPERS}})
    if strays:
        out.append(f"client {CLIENT}: has mappers besides its own: {', '.join(strays)}")
    if secret_of(run, cid) != secret:
        out.append(f"client {CLIENT}: its secret differs from the Secret {CLIENT}")
    return out


def apply(run, say, domain, secret):
    client = find(run)
    want = wanted(domain)
    if client is None:
        run(["create", "clients", "-f", "-"], dict(want, secret=secret, defaultClientScopes=["basic"],
                                                    optionalClientScopes=[], protocolMappers=MAPPERS))
        client = find(run)
        if client is None:
            raise Failed(f"client {CLIENT}: not found after creating it")
        say(f"client {CLIENT}: created")
    elif not same(client, want) or secret_of(run, client["id"]) != secret:
        run(["update", f"clients/{client['id']}", "-f", "-"], dict(merged(client, want), secret=secret))
        say(f"client {CLIENT}: settings and secret set")
    cid = client["id"]
    for kind in ("default-client-scopes", "optional-client-scopes"):
        for s in get(run, f"clients/{cid}/{kind}"):
            if not (kind == "default-client-scopes" and s.get("name") == "basic"):
                run(["delete", f"clients/{cid}/{kind}/{s['id']}"])
                say(f"client {CLIENT}: client scope {s.get('name')} removed")
    if "basic" not in [s.get("name") for s in get(run, f"clients/{cid}/default-client-scopes")]:
        basic = [s for s in get(run, "client-scopes") if s.get("name") == "basic"]
        if len(basic) != 1:
            raise Failed(f"realm {REALM}: no client scope basic")
        run(["update", f"clients/{cid}/default-client-scopes/{basic[0]['id']}"])
        say(f"client {CLIENT}: client scope basic added")
    have = {r.get("name") for r in get(run, f"clients/{cid}/roles")}
    for name, description in ROLES.items():
        if name not in have:
            run(["create", f"clients/{cid}/roles", "-f", "-"], {"name": name, "description": description})
            say(f"client {CLIENT}: role {name} created")
    present = get(run, f"clients/{cid}/protocol-mappers/models")
    for m in MAPPERS:
        mine = [p for p in present if p.get("name") == m["name"]]
        for extra in mine[1:]:
            run(["delete", f"clients/{cid}/protocol-mappers/models/{extra['id']}"])
        if not mine:
            run(["create", f"clients/{cid}/protocol-mappers/models", "-f", "-"], m)
            say(f"client {CLIENT}: mapper {m['name']} created")
        elif not same(mine[0], m):
            run(["update", f"clients/{cid}/protocol-mappers/models/{mine[0]['id']}", "-f", "-"],
                dict(m, id=mine[0]["id"]))
            say(f"client {CLIENT}: mapper {m['name']} updated")
    for p in present:
        if p.get("name") not in {m["name"] for m in MAPPERS}:
            run(["delete", f"clients/{cid}/protocol-mappers/models/{p['id']}"])
            say(f"client {CLIENT}: mapper {p.get('name')} removed")
    left = problems(run, domain, secret)
    if left:
        raise Failed("; ".join(left))
    say(f"client {CLIENT}: as wanted; grant operators a role on it (README.md)")


def main(argv=None, run=None, read=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--pod", required=True, help="a Keycloak pod you signed in to with kcadm.sh")
    ap.add_argument("--context", help="kubectl context (default: the current one)")
    ap.add_argument("--domain", help="the platform's domain (default: the settings)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("apply", allow_abbrev=False)
    sub.add_parser("check", allow_abbrev=False)
    args = ap.parse_args(argv)
    run = run or kcadm(args.context, args.pod)
    read = read or secret_reader(args.context)
    secret = None
    try:
        domain = domain_from(args)
        secret = read()
        if args.cmd == "apply":
            apply(run, print, domain, secret)
        else:
            left = problems(run, domain, secret)
            for p in left:
                print(f"client: {p}", file=sys.stderr)
            if left:
                return 1
            print(f"client {CLIENT}: as wanted")
    except Failed as e:
        print(f"client: {redact(str(e), secret)}", file=sys.stderr)
        return 1
    return 0


def redact(text, secret):
    """An error's text without the secret, should a tool ever echo it, and bounded."""
    if secret:
        text = text.replace(secret, "[the client secret]")
    return text if len(text) <= 2000 else text[:2000] + " [...]"


if __name__ == "__main__":
    sys.exit(main())
