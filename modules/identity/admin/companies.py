"""Link each company's identity provider to exactly one company (decision 0007). A platform
administrator runs it, one administrator at a time; it changes the realm through Keycloak's own
kcadm.sh in a Keycloak pod (kubectl exec), signed in as the README shows.

  prepare   the realm's groundwork, safe to run again: the user attribute `company` (only
            administrators set it), the `company` and `groups` claims in the `mcp` scope, the `auth_time` claim
            in the `basic` scope (when the user last signed in; decision 0021), the first sign-in flow
            `broker-first-login` (creates an account only when none with that username or email
            exists, never links one), and self-service account linking switched off, so no user
            can attach another company's provider to an account.
  link      check the provider, prepare, then create or update the link for one company: an OpenID
            Connect provider whose alias is the company. Every sign-in through it sets `company` to
            that company, whatever the provider sends; the client secret comes from Keycloak's vault
            (Secret keycloak-vault, key mcp_<company>). A client's `max_age` is passed on, so a
            fresh sign-in the platform asks for happens at the company. A new link is created disabled; an existing
            one keeps its state. An issuer already linked to another company, or a company already
            linked to another issuer, is refused. With --same-keycloak the provider is a realm of
            this Keycloak: Keycloak reads its discovery document and calls its token, key and
            userinfo endpoints on its own Service inside the cluster, never through the public
            host; browsers still use the public sign-in URL.
  enable    check the link is complete (its two mappers and nothing else, `max_age` passed on),
            then switch it on.
  disable   switch a link off: no new sign-ins through it.
  list      the linked companies, read-only; flags a link that does not pass max_age on.

Usage:
  python modules/identity/admin/companies.py --pod POD [--context NAME] prepare
  python modules/identity/admin/companies.py --pod POD link --company acme \\
      --issuer https://login.example.invalid/acme --client-id platform [--display-name "Acme"]
      [--same-keycloak]
  python modules/identity/admin/companies.py --pod POD enable --company acme
  python modules/identity/admin/companies.py --pod POD list
"""
import argparse
import json
import re
import subprocess
import sys
import urllib.parse

REALM = "mcp"
FLOW = "broker-first-login"
CREATE_IF_UNIQUE = "idp-create-user-if-unique"
LINK_ACTION = "idp_link"
KCADM = "/opt/keycloak/bin/kcadm.sh"
PAGE = 100
# Discovery URLs a link carries only when the provider publishes them.
OPTIONAL_URLS = ("userInfoUrl", "logoutUrl")
# This module's Keycloak inside the cluster (base/keycloak.yaml), for a provider that is one of its
# own realms; the cluster network already carries the replicas' session traffic.
SERVICE = "http://keycloak.keycloak.svc:8080"
# The endpoints Keycloak itself calls; the others are for browsers.
BACK_CHANNEL = ("tokenUrl", "jwksUrl", "userInfoUrl")
# A company is a lowercase name: also the provider's alias and part of the vault key.
COMPANY = re.compile(r"[a-z]([a-z0-9-]{0,38}[a-z0-9])?")
# The gateway's metrics, traces and access log label a call without a company `unknown`, so a
# company of that name would be counted with them.
RESERVED = "unknown"
COMPANY_ATTRIBUTE = {
    "name": "company",
    "displayName": "Company",
    "validations": {"pattern": {"pattern": "^(?!unknown$)[a-z]([a-z0-9-]{0,38}[a-z0-9])?$",
                                "error-message": "A company is a lowercase name other than unknown."}},
    "permissions": {"view": ["admin", "user"], "edit": ["admin"]},
    "multivalued": False,
}
# The same mapper realm.json imports into the mcp scope (a unit test keeps the two equal).
COMPANY_CLAIM = {
    "name": "company",
    "protocol": "openid-connect",
    "protocolMapper": "oidc-usermodel-attribute-mapper",
    "config": {
        "user.attribute": "company",
        "claim.name": "company",
        "jsonType.label": "String",
        "multivalued": "false",
        "access.token.claim": "true",
        "id.token.claim": "false",
        "userinfo.token.claim": "false",
        "introspection.token.claim": "true",
    },
}
# The user's groups as full paths (/acme/sales/emea): a rule for a group also matches the groups
# below it. In access tokens and introspection, as company is; never in ID tokens or userinfo.
GROUPS_CLAIM = {
    "name": "groups",
    "protocol": "openid-connect",
    "protocolMapper": "oidc-group-membership-mapper",
    "config": {
        "claim.name": "groups",
        "full.path": "true",
        "access.token.claim": "true",
        "id.token.claim": "false",
        "userinfo.token.claim": "false",
        "introspection.token.claim": "true",
    },
}
CLAIMS = (COMPANY_CLAIM, GROUPS_CLAIM)

# The same mapper realm.json imports into the basic scope: when the user last signed in, which
# approves a call to a tool marked for approval (decision 0021).
AUTH_TIME_CLAIM = {
    "name": "auth_time",
    "protocol": "openid-connect",
    "protocolMapper": "oidc-usersessionmodel-note-mapper",
    "config": {
        "user.session.note": "AUTH_TIME",
        "claim.name": "auth_time",
        "jsonType.label": "long",
        "id.token.claim": "true",
        "access.token.claim": "true",
        "userinfo.token.claim": "true",
        "introspection.token.claim": "true",
    },
}


class Failed(Exception):
    pass


class NotFound(Failed):
    pass


def kcadm(context, pod):
    """run(args, body=None) -> stdout of kcadm.sh in `pod`; `body` goes to its stdin as JSON."""
    def run(args, body=None):
        cmd = (["kubectl"] + (["--context", context] if context else [])
               + ["-n", "keycloak", "exec", "-i", pod, "-c", "keycloak", "--", KCADM]
               + args + ["-r", REALM, "--config", "/tmp/kcadm.config"])
        try:
            # Decode after capture so decoding errors reach this caller on Windows too.
            data = json.dumps(body).encode("utf-8") if body is not None else b""
            r = subprocess.run(cmd, input=data, capture_output=True, timeout=120)
            stdout = r.stdout.decode("utf-8")
            stderr = r.stderr.decode("utf-8")
        except UnicodeError:
            raise Failed("kcadm.sh returned invalid UTF-8") from None
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failed(f"kcadm.sh {' '.join(args)}: {e}")
        if r.returncode != 0:
            message = (stderr or stdout).strip()
            error = NotFound if "Resource not found" in message else Failed
            raise error(f"kcadm.sh {' '.join(args)}: {message}")
        return stdout
    return run


def vault_check(context):
    """vault_missing(company) -> the Keycloak pods that cannot read the company's vault file, or
    hold it empty (test -r and -s in each pod; the secret itself is never read)."""
    def missing(company):
        base = ["kubectl"] + (["--context", context] if context else []) + ["-n", "keycloak"]
        try:
            r = subprocess.run(base + ["get", "pods", "-l", "app=keycloak", "-o", "json"],
                               capture_output=True, text=True, timeout=60)
            pods = json.loads(r.stdout).get("items", []) if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pods = None
        if not pods:
            raise Failed("cannot list the Keycloak pods to check the vault")
        lacking = []
        for p in pods:
            name = p["metadata"]["name"]
            try:
                path = f"/opt/keycloak/vault/{REALM}_{company}"
                t = subprocess.run(base + ["exec", name, "-c", "keycloak", "--", "test", "-r", path,
                                           "-a", "-s", path],
                                   capture_output=True, text=True, timeout=60)
                ok = t.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            if not ok:
                lacking.append(name)
        return lacking
    return missing


def get(run, path, query=()):
    args = ["get", path]
    for q in query:
        args += ["-q", q]
    text = run(args)
    try:
        return json.loads(text)
    except ValueError:
        raise Failed(f"kcadm.sh get {path}: not JSON")


def providers(run):
    """Every identity provider of the realm, page by page."""
    found, first = [], 0
    while True:
        page = get(run, "identity-provider/instances", (f"first={first}", f"max={PAGE}"))
        if not isinstance(page, list):
            raise Failed("kcadm.sh get identity-provider/instances: not a list")
        found += page
        if len(page) < PAGE:
            return found
        first += PAGE


def provider_named(run, company):
    """The provider whose alias is `company`. Keycloak also answers this path for an internal id,
    so the alias it returns is checked."""
    try:
        found = get(run, f"identity-provider/instances/{company}")
    except NotFound:
        return None
    if not isinstance(found, dict) or found.get("alias") != company:
        raise Failed(f"{company!r} names another provider's internal id, not a company's alias")
    return found


def issuers(p):
    """The issuers a provider accepts: Keycloak reads a stored issuer as a comma-separated list."""
    return {i.strip() for i in str(p.get("config", {}).get("issuer") or "").split(",") if i.strip()}


def printable(text):
    return isinstance(text, str) and bool(text) and all(0x20 <= ord(c) <= 0x7e for c in text)


def check_company(company, reserved_ok=False):
    """reserved_ok: only to switch off a link made before the name was reserved."""
    if not isinstance(company, str) or not COMPANY.fullmatch(company):
        raise Failed(f"--company {company!r}: a lowercase name of letters, digits and dashes, "
                     "starting with a letter, not ending with a dash, at most 40 characters")
    if company == RESERVED and not reserved_ok:
        raise Failed(f"--company {RESERVED}: reserved, the gateway labels calls without a company "
                     f"{RESERVED}; link the company under another name")


def check_issuer(issuer):
    """The provider's issuer: https, a host, no credentials, query, fragment, spaces or commas
    (Keycloak reads a comma as a list of issuers)."""
    ok = printable(issuer) and not any(c in issuer for c in " ,?#")
    try:
        parts = urllib.parse.urlsplit(issuer) if ok else None
        ok = (parts is not None and parts.scheme == "https" and bool(parts.hostname)
              and not parts.username and not parts.password and parts.port != 0)
    except ValueError:
        ok = False
    if not ok:
        raise Failed(f"--issuer {issuer!r}: an https URL with a host and no credentials, query, "
                     "fragment, spaces or commas")


def prepare(run, say):
    """The realm's groundwork; checks everything first, then changes only what differs."""
    profile = get(run, "users/profile")
    attributes = profile.get("attributes") or []
    current = [a for a in attributes if a.get("name") == "company"]

    scopes = [sc for sc in get(run, "client-scopes") if sc.get("name") == "mcp"]
    if len(scopes) != 1:
        raise Failed(f"client scope mcp: found {len(scopes)}, expected 1")
    models = f"client-scopes/{scopes[0]['id']}/protocol-mappers/models"
    present = get(run, models)
    found = {}
    for wanted in CLAIMS:
        found[wanted["name"]] = [m for m in present if m.get("name") == wanted["name"]]
        if len(found[wanted["name"]]) > 1:
            raise Failed(f"client scope mcp has {len(found[wanted['name']])} mappers named "
                         f"{wanted['name']}; remove all but one")
        # Keycloak keeps a stored mapper's protocol on update, so only removing it repairs that.
        for m in found[wanted["name"]]:
            if m.get("protocol") != wanted["protocol"]:
                raise Failed(f"client scope mcp: mapper {wanted['name']} has protocol "
                             f"{m.get('protocol')}, not {wanted['protocol']}; remove it by hand, "
                             "then run prepare again")

    basic = [sc for sc in get(run, "client-scopes") if sc.get("name") == "basic"]
    if len(basic) != 1:
        raise Failed(f"client scope basic: found {len(basic)}, expected 1")
    basic_models = f"client-scopes/{basic[0]['id']}/protocol-mappers/models"
    auth_time = [m for m in get(run, basic_models) if m.get("name") == "auth_time"]
    if len(auth_time) > 1:
        raise Failed(f"client scope basic has {len(auth_time)} mappers named auth_time; remove all but one")
    if auth_time and auth_time[0].get("protocol") != AUTH_TIME_CLAIM["protocol"]:
        raise Failed(f"client scope basic: mapper auth_time has protocol {auth_time[0].get('protocol')}, "
                     f"not {AUTH_TIME_CLAIM['protocol']}; rename or remove it by hand, then run prepare again")

    action = get(run, f"authentication/required-actions/{LINK_ACTION}")

    flows = [fl for fl in get(run, "authentication/flows") if fl.get("alias") == FLOW]
    executions = []
    if flows:
        if not flows[0].get("topLevel") or flows[0].get("providerId") != "basic-flow":
            raise Failed(f"flow {FLOW} exists but is not a top-level basic flow; remove it by hand")
        executions = get(run, f"authentication/flows/{FLOW}/executions")
        # Empty is a flow an earlier run created but did not finish: completed below.
        if executions:
            check_flow_steps(executions)
    else:
        # The list holds top-level flows only; a subflow may already have the name.
        try:
            get(run, f"authentication/flows/{FLOW}/executions")
        except NotFound:
            pass
        else:
            raise Failed(f"flow {FLOW} is the name of a subflow; rename that subflow by hand")

    if current != [COMPANY_ATTRIBUTE]:
        profile["attributes"] = [a for a in attributes if a.get("name") != "company"]
        profile["attributes"].append(dict(COMPANY_ATTRIBUTE))
        run(["update", "users/profile", "-f", "-"], profile)
        say("user attribute company: set (only administrators edit it)")
    else:
        say("user attribute company: as required")

    for wanted in CLAIMS:
        claim, name = found[wanted["name"]], wanted["name"]
        if not claim:
            run(["create", models, "-f", "-"], wanted)
            say(f"claim {name}: added to the mcp scope")
        elif {k: claim[0].get(k) for k in wanted} != wanted:
            run(["update", f"{models}/{claim[0]['id']}", "-f", "-"], dict(wanted, id=claim[0]["id"]))
            say(f"claim {name}: corrected in the mcp scope")
        else:
            say(f"claim {name}: as required")

    if not auth_time:
        run(["create", basic_models, "-f", "-"], AUTH_TIME_CLAIM)
        say("claim auth_time: added to the basic scope")
    elif {k: auth_time[0].get(k) for k in AUTH_TIME_CLAIM} != AUTH_TIME_CLAIM:
        run(["update", f"{basic_models}/{auth_time[0]['id']}", "-f", "-"],
            dict(AUTH_TIME_CLAIM, id=auth_time[0]["id"]))
        say("claim auth_time: corrected in the basic scope")
    else:
        say("claim auth_time: as required")

    if action.get("enabled"):
        run(["update", f"authentication/required-actions/{LINK_ACTION}", "-f", "-"],
            dict(action, enabled=False))
    say("self-service account linking: off")

    if not flows:
        run(["create", "authentication/flows", "-f", "-"],
            {"alias": FLOW, "providerId": "basic-flow", "topLevel": True, "builtIn": False,
             "description": "First sign-in through a company's provider: create the account only "
                            "when none with that username or email exists; never link one."})
    if not executions:
        run(["create", f"authentication/flows/{FLOW}/executions/execution", "-f", "-"],
            {"provider": CREATE_IF_UNIQUE})
        executions = get(run, f"authentication/flows/{FLOW}/executions")
        check_flow_steps(executions)
    if executions[0].get("requirement") != "REQUIRED":
        run(["update", f"authentication/flows/{FLOW}/executions", "-f", "-"],
            dict(executions[0], requirement="REQUIRED"))
    say(f"flow {FLOW}: only {CREATE_IF_UNIQUE}, required")


def check_flow_steps(executions):
    if [e.get("providerId") for e in executions] != [CREATE_IF_UNIQUE]:  # also refuses none
        # Anything else (a step that links existing accounts) is not ours to keep.
        steps = ", ".join(str(e.get("displayName") or e.get("providerId")) for e in executions)
        raise Failed(f"flow {FLOW} must hold only {CREATE_IF_UNIQUE}, it holds: {steps}; "
                     "fix it by hand")


def check_flow(run):
    """The first sign-in flow as prepare leaves it, read-only."""
    flows = [fl for fl in get(run, "authentication/flows") if fl.get("alias") == FLOW]
    if not flows or not flows[0].get("topLevel") or flows[0].get("providerId") != "basic-flow":
        raise Failed(f"flow {FLOW} is missing or not a top-level basic flow; run prepare first")
    executions = get(run, f"authentication/flows/{FLOW}/executions")
    check_flow_steps(executions)
    if executions[0].get("requirement") != "REQUIRED":
        raise Failed(f"flow {FLOW}: its step is not required; run prepare")


def discovery(run, issuer, same_keycloak=False):
    """The provider's endpoints, read by Keycloak from its discovery document. Writes nothing.
    same_keycloak: the provider is a realm of this Keycloak, read on its Service (SERVICE), and the
    endpoints Keycloak calls itself are moved there."""
    path = urllib.parse.urlsplit(issuer).path
    if same_keycloak:
        realm = re.fullmatch(r"/realms/([^/]+)", path)
        # Never the platform's own realm, nor master (whose users administer Keycloak).
        if not realm or realm.group(1) in (REALM, "master"):
            raise Failed(f"--issuer {issuer!r}: with --same-keycloak, https://<host>/realms/<realm> "
                         f"for a realm other than {REALM} and master")
        url = SERVICE + path + "/.well-known/openid-configuration"
    else:
        url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    try:
        text = run(["create", "identity-provider/import-config", "-f", "-", "-o"],
                   {"providerId": "oidc", "fromUrl": url})
    except Failed as e:
        hint = "" if same_keycloak else " (for a realm of this Keycloak, add --same-keycloak)"
        raise Failed(f"Keycloak could not read {url}{hint}; its log says why: {e}")
    try:
        config = json.loads(text)
    except ValueError:
        raise Failed(f"{url}: Keycloak did not return a provider configuration")
    if not isinstance(config, dict) or config.get("issuer") != issuer:
        found = config.get("issuer") if isinstance(config, dict) else None
        raise Failed(f"{url}: its issuer is {found!r}, not {issuer!r}")
    for key in ("authorizationUrl", "tokenUrl", "jwksUrl"):
        if not str(config.get(key, "")).startswith("https://"):
            raise Failed(f"{url}: no https {key}")
    for key in OPTIONAL_URLS:
        # Keycloak sends the user's access token to the userinfo URL on each sign-in.
        if config.get(key) and not str(config[key]).startswith("https://"):
            raise Failed(f"{url}: its {key} is not https")
    if same_keycloak:
        # Only endpoints under the issuer move, so they stay this realm's.
        for key in BACK_CHANNEL:
            if config.get(key):
                if not str(config[key]).startswith(issuer + "/"):
                    raise Failed(f"{url}: its {key} is not under {issuer}")
                config[key] = SERVICE + path + config[key][len(issuer):]
    return config


def provider(company, display_name, client_id, config, enabled):
    return {
        "alias": company,
        "displayName": display_name,
        "providerId": "oidc",
        "enabled": enabled,
        # The provider's own email verification is not trusted, and its tokens are not kept.
        "trustEmail": False,
        "storeToken": False,
        "linkOnly": False,
        "firstBrokerLoginFlowAlias": FLOW,
        "config": {
            "issuer": config["issuer"],
            "authorizationUrl": config["authorizationUrl"],
            "tokenUrl": config["tokenUrl"],
            "jwksUrl": config["jwksUrl"],
            **({"userInfoUrl": config["userInfoUrl"]} if config.get("userInfoUrl") else {}),
            **({"logoutUrl": config["logoutUrl"]} if config.get("logoutUrl") else {}),
            "useJwksUrl": "true",
            "validateSignature": "true",
            "clientId": client_id,
            "clientAuthMethod": "client_secret_post",
            "clientSecret": "${vault.%s}" % company,
            "pkceEnabled": "true",
            "pkceMethod": "S256",
            "defaultScope": "openid profile email",
            # A client's max_age reaches the company's provider: a fresh sign-in is made there.
            "passMaxAge": "true",
            "syncMode": "FORCE",
        },
    }


def mappers(company):
    return [
        # The company comes from this link, never from the provider (decision 0007).
        {"name": "company", "identityProviderAlias": company,
         "identityProviderMapper": "hardcoded-attribute-idp-mapper",
         "config": {"syncMode": "FORCE", "attribute": "company", "attribute.value": company}},
        # A user is (issuer, subject): the username is the company and the provider's subject.
        {"name": "username", "identityProviderAlias": company,
         "identityProviderMapper": "oidc-username-idp-mapper",
         "config": {"syncMode": "FORCE", "template": "${ALIAS}.${CLAIM.sub}", "target": "LOCAL"}},
    ]


def same(current, wanted):
    """Whether `current` holds every field of `wanted` (nested dicts compared the same way)."""
    if isinstance(wanted, dict):
        return isinstance(current, dict) and all(same(current.get(k), v) for k, v in wanted.items())
    return current == wanted


def check_mappers(run, company):
    """The link's mappers, refusing any but its own two, each once."""
    present = get(run, f"identity-provider/instances/{company}/mappers")
    names = [m.get("name") for m in present]
    wanted = {m["name"] for m in mappers(company)}
    strays = sorted({str(n) for n in names if n not in wanted} | {n for n in wanted if names.count(n) > 1})
    if strays:
        raise Failed(f"provider {company} has mappers besides its own, or twice: {', '.join(strays)}; "
                     "remove them by hand")
    return {m["name"]: m for m in present}


def link(run, say, company, issuer, client_id, display_name, same_keycloak=False):
    check_company(company)
    check_issuer(issuer)
    if not printable(client_id):
        raise Failed("--client-id: printable ASCII, not empty")
    if not printable(display_name):
        raise Failed("--display-name: printable ASCII, not empty")
    current = provider_named(run, company)
    if current is not None:
        bound = current.get("config", {}).get("issuer")
        if issuers(current) != {issuer} or bound != issuer:
            raise Failed(f"company {company} is linked to issuer {bound}, not {issuer}; moving a "
                         "company to another issuer is a migration (README), not a link")
        present = check_mappers(run, company)
        if current.get("enabled") and not all(same(present.get(m["name"]), m) for m in mappers(company)):
            raise Failed(f"provider {company} is enabled but its mappers are missing or changed; "
                         f"disable it first (disable --company {company}), then link and enable it")
    for other in providers(run):
        if other.get("alias") != company and issuer in issuers(other):
            raise Failed(f"issuer {issuer} is already linked to {other.get('alias')}; one issuer "
                         "serves one company")
    config = discovery(run, issuer, same_keycloak)
    prepare(run, say)
    enabled = bool(current.get("enabled")) if current is not None else False
    rep = provider(company, display_name, client_id, config, enabled)
    if current is None:
        run(["create", "identity-provider/instances", "-f", "-"], rep)
        say(f"provider {company}: created, disabled, issuer {issuer}")
    elif not same(current, rep) or any(k in current.get("config", {}) and k not in rep["config"]
                                         for k in OPTIONAL_URLS):
        run(["update", f"identity-provider/instances/{company}", "-f", "-"], rep)
        say(f"provider {company}: updated, issuer {issuer}")
    else:
        say(f"provider {company}: as required")
    present = check_mappers(run, company)
    for mapper in mappers(company):
        old = present.get(mapper["name"])
        if old is None:
            run(["create", f"identity-provider/instances/{company}/mappers", "-f", "-"], mapper)
        elif not same(old, mapper):
            run(["update", f"identity-provider/instances/{company}/mappers/{old['id']}", "-f", "-"],
                dict(mapper, id=old["id"]))
    say(f"provider {company}: sets company={company} on every sign-in; client secret from the "
        f"vault key {REALM}_{company} (Secret keycloak-vault)")
    if not enabled:
        say(f"provider {company}: disabled; switch it on with: enable --company {company}")


def switch(run, say, company, on, vault_missing=None):
    """Switch a link on or off. On needs a complete link: both mappers, the vault key, the first
    sign-in flow, and the secret file in every Keycloak pod (`vault_missing(company)` lists the pods
    without it)."""
    # A link named before the name was reserved may still be switched off.
    check_company(company, reserved_ok=not on)
    current = provider_named(run, company)
    if current is None:
        if company == RESERVED:
            raise Failed(f"no provider named {RESERVED} to disable")
        raise Failed(f"company {company} has no provider; link it first")
    if on:
        present = check_mappers(run, company)
        for mapper in mappers(company):
            if not same(present.get(mapper["name"]), mapper):
                raise Failed(f"provider {company}: mapper {mapper['name']} is missing or changed; "
                             "run link again first")
        if current.get("config", {}).get("clientSecret") != "${vault.%s}" % company:
            raise Failed(f"provider {company}: its client secret is not the vault key; run link again")
        if current.get("firstBrokerLoginFlowAlias") != FLOW:
            raise Failed(f"provider {company}: its first sign-in flow is not {FLOW}; run link again")
        if current.get("config", {}).get("passMaxAge") != "true":
            raise Failed(f"provider {company}: it does not pass max_age on, so a fresh sign-in would "
                         "not reach the company; run link again")
        check_flow(run)
        missing = vault_missing(company) if vault_missing else []
        if missing:
            raise Failed(f"provider {company}: the vault key {REALM}_{company} is not readable yet in "
                         f"{', '.join(missing)}; add it to Secret keycloak-vault and wait for the pods")
    if bool(current.get("enabled")) != on:
        run(["update", f"identity-provider/instances/{company}", "-f", "-"], dict(current, enabled=on))
    say(f"provider {company}: {'enabled' if on else 'disabled'}")


def listing(run, say):
    for p in sorted(providers(run), key=lambda p: p.get("alias", "")):
        alias = p.get("alias", "")
        sets = [m.get("config", {}).get("attribute.value")
                for m in get(run, f"identity-provider/instances/{alias}/mappers")
                if m.get("identityProviderMapper") == "hardcoded-attribute-idp-mapper"
                and m.get("config", {}).get("attribute") == "company"]
        state = "enabled" if p.get("enabled") else "disabled"
        company = sets[0] if len(sets) == 1 else f"NOT LINKED ({len(sets)} company mappers)"
        # Without it, Keycloak renews auth_time on a silent sign-in at the company: run link again.
        passed = "" if p.get("config", {}).get("passMaxAge") == "true" else ", max_age NOT PASSED ON"
        say(f"{alias}: company={company}, {state}, issuer {p.get('config', {}).get('issuer')}{passed}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--pod", required=True, help="a Keycloak pod you signed in to with kcadm.sh")
    ap.add_argument("--context", help="kubectl context (default: the current one)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prepare", allow_abbrev=False)
    ln = sub.add_parser("link", allow_abbrev=False)
    ln.add_argument("--company", required=True)
    ln.add_argument("--issuer", required=True)
    ln.add_argument("--client-id", required=True)
    ln.add_argument("--display-name")
    ln.add_argument("--same-keycloak", action="store_true",
                    help="the provider is a realm of this Keycloak (its server-to-server calls stay in the cluster)")
    for name in ("enable", "disable"):
        sub.add_parser(name, allow_abbrev=False).add_argument("--company", required=True)
    sub.add_parser("list", allow_abbrev=False)
    args = ap.parse_args(argv)
    run = kcadm(args.context, args.pod)
    try:
        if args.cmd == "prepare":
            prepare(run, print)
        elif args.cmd == "link":
            link(run, print, args.company, args.issuer, args.client_id,
                 args.display_name or args.company, args.same_keycloak)
        elif args.cmd in ("enable", "disable"):
            switch(run, print, args.company, args.cmd == "enable", vault_check(args.context))
        else:
            listing(run, print)
    except Failed as e:
        print(f"companies: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
