#!/usr/bin/env python3
"""The gateway's acceptance check: what it must let through and what it must refuse.

Run it against an installed platform with the identity, gateway and mcp-test modules enabled:

  MCP_SMOKE_SECRET=<the keycloak-admin Secret's smoke-client-secret> \\
    python modules/gateway/tests/acceptance.py [--domain DOMAIN]

The domain comes from --domain, else PLATFORM_DOMAIN, else cluster.domain in
config/platform.local.toml; the limits from --user-requests, --user-burst and --message-bytes, else
[limits] there. It also asks the ratelimit module's service whether the gateway charged the shared
count: forward its HTTP port first (kubectl -n ratelimit port-forward deployment/ratelimit 8080:8080);
--ratelimit-url or RATELIMIT_URL changes the address (default http://127.0.0.1:8080). MCP_URL and AUTH_URL override the hosts it derives from it (mcp.DOMAIN,
auth.DOMAIN); CA_FILE adds a CA bundle for a local certificate authority. Standard library only;
it changes nothing in the identity provider or the cluster. It needs the mcp-test module's tool
marked for approval (get-env). Its approval needs a person: with APPROVAL_COMPANY,
APPROVAL_USERNAME and APPROVAL_PASSWORD set for a test user at a linked company, it signs that
user in as a client would (prompt=login) and checks the tool is served; without them that check is
reported as not run. For full acceptance use --approval-window with the installed max_age and
--company-issuer with the test company's Keycloak realm URL. This requires the user checks,
waits for the approval to expire and checks refresh. Exit 0 when every required check passes.
"""
import argparse
import base64
import hashlib
import http.client
import http.cookiejar
import html
import json
import os
import re
import secrets
import ssl
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
INIT = {"protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "platform-acceptance", "version": "1"}}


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
        sys.exit(f"no domain: pass --domain, set PLATFORM_DOMAIN, or set cluster.domain in {path} ({e})")


# The longest wait a refusal may ask for: the shared count's window is one minute.
MAX_RETRY = 60
# How long the limits check sends calls before it gives up waiting for a refusal: two windows.
LIMIT_SECONDS = 130
LIMIT_FLAGS = {"user_requests_per_second": "--user-requests", "user_burst": "--user-burst",
               "message_bytes": "--message-bytes"}


def limits_from(args):
    """The user limit and the largest message: each from its flag, else [limits] in the settings."""
    path = os.path.join(ROOT, "config", "platform.local.toml")
    try:
        with open(path, "rb") as f:
            settings = tomllib.load(f).get("limits", {})
    except (OSError, tomllib.TOMLDecodeError):
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    found = {}
    for key, flag in LIMIT_FLAGS.items():
        value = getattr(args, key)
        value = settings.get(key) if value is None else value
        if not isinstance(value, int) or isinstance(value, bool):
            sys.exit(f"no limits.{key}: pass {flag} or set it in {path}")
        found[key] = value
    return found


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Gateway:
    def __init__(self, domain, secret, ca_file):
        self.mcp = os.environ.get("MCP_URL", f"https://mcp.{domain}/mcp")
        self.realm = os.environ.get("AUTH_URL", f"https://auth.{domain}") + "/realms/mcp"
        self.secret = secret
        ctx = ssl.create_default_context(cafile=ca_file)
        self.ctx = ctx
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirect)
        self.results = []
        self.not_run = []
        self.clock = time.time
        self.sleep = time.sleep

    def http(self, url, data=None, headers=None, method=None):
        if isinstance(data, dict):
            data = urllib.parse.urlencode(data)
        body = data.encode() if isinstance(data, str) else None
        request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        try:
            with self.opener.open(request, timeout=20) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read().decode()

    def browser(self):
        """fetch(url, form=None) -> (status, headers, body) with a browser's own cookies, no redirects."""
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=self.ctx), _NoRedirect,
                                             urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def fetch(url, form=None):
            body = urllib.parse.urlencode(form).encode() if form is not None else None
            try:
                with opener.open(urllib.request.Request(url, data=body), timeout=20) as resp:
                    return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode()
            except urllib.error.HTTPError as err:
                return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read().decode()
        return fetch

    def json_doc(self, url):
        """A metadata document: its fields only when it came back with 200."""
        status, _, body = self.http(url)
        try:
            doc = json.loads(body) if status == 200 else {}
        except ValueError:
            doc = {}
        return status, doc if isinstance(doc, dict) else {}

    def token(self, client_id):
        status, _, body = self.http(f"{self.realm}/protocol/openid-connect/token", {
            "grant_type": "client_credentials", "client_id": client_id, "client_secret": self.secret})
        if status != 200:
            sys.exit(f"no token for {client_id}: HTTP {status}")
        return json.loads(body)["access_token"]

    def rpc(self, tok, method, params=None, session=None, msg_id=1):
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
        if tok:
            headers["authorization"] = f"Bearer {tok}"
        if session:
            headers["mcp-session-id"] = session
        msg = {"jsonrpc": "2.0", "method": method}
        if msg_id is not None:
            msg["id"] = msg_id
        if params is not None:
            msg["params"] = params
        status, hdrs, body = self.http(self.mcp, json.dumps(msg), headers, "POST")
        events = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
        text = events[-1] if events else body.strip()
        try:
            reply = json.loads(text) if text.startswith("{") else None
        except ValueError:
            reply = None
        return status, hdrs, reply

    def check(self, name, ok, detail=""):
        self.results.append(bool(ok))
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}".rstrip())


def answered(status, reply):
    """HTTP 200 and a JSON-RPC result, not a JSON-RPC error."""
    return (status == 200 and isinstance(reply, dict) and isinstance(reply.get("result"), dict)
            and "error" not in reply)


def tool_text(reply):
    """The text a successful tool call returned; None for a tool error or no result."""
    result = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(result, dict) or result.get("isError"):
        return None
    return " ".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))


def claims(tok):
    part = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def header(tok):
    part = tok.split(".")[0]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def audiences(tok):
    aud = claims(tok).get("aud")
    return aud if isinstance(aud, list) else [aud]


def unsigned(tok):
    """The same token with alg none and no signature; every other header field (the key id) kept,
    so a refusal can only come from the missing signature."""
    head, payload, _ = tok.split(".")
    return f"{b64(dict(header(tok), alg='none'))}.{payload}."


def discovery(g):
    """Refused without a token, and the discovery an MCP client makes after that refusal."""
    status, hdrs, _ = g.rpc(None, "initialize", INIT)
    challenge = hdrs.get("www-authenticate", "")
    g.check("no token -> 401 with resource_metadata", status == 401 and "resource_metadata=" in challenge, str(status))
    found = re.search(r'resource_metadata="([^"]+)"', challenge)
    status, prm = g.json_doc(found.group(1)) if found else (0, {})
    g.check("protected resource metadata names the endpoint", prm.get("resource") == g.mcp,
            f"{status} {prm.get('resource', '')}")
    # Clients check the issuer in the sign-in response (RFC 9207) against the authorization server
    # they discovered, and the identity provider answers with its own: the metadata must name it.
    g.check("protected resource metadata names the identity provider",
            prm.get("authorization_servers") == [g.realm], str(prm.get("authorization_servers")))
    url = urllib.parse.urlparse(g.mcp)
    origin = f"{url.scheme}://{url.netloc}"
    status, root_prm = g.json_doc(f"{origin}/.well-known/oauth-protected-resource")
    g.check("root resource metadata names the identity provider",
            root_prm.get("authorization_servers") == [g.realm], f"{status} {root_prm.get('authorization_servers')}")
    for path in (f"/.well-known/oauth-authorization-server{url.path}", "/.well-known/oauth-authorization-server"):
        status, _, _ = g.http(origin + path)
        g.check(f"gateway serves no authorization server metadata at {path}", status == 404, str(status))


def sign_in(g):
    """The identity provider's side of a client's sign-in."""
    status, asm = g.json_doc(f"{g.realm}/.well-known/openid-configuration")
    g.check("identity metadata has its issuer, S256 and the issuer in sign-in responses",
            asm.get("issuer") == g.realm and "S256" in asm.get("code_challenge_methods_supported", [])
            and asm.get("authorization_response_iss_parameter_supported") is True,
            f"{status} {asm.get('issuer', '')}")
    # RFC 8414's well-known form, which MCP clients try first.
    realm = urllib.parse.urlparse(g.realm)
    status, rfc8414 = g.json_doc(f"{realm.scheme}://{realm.netloc}/.well-known/oauth-authorization-server{realm.path}")
    g.check("identity metadata at the RFC 8414 address", rfc8414.get("issuer") == g.realm,
            f"{status} {rfc8414.get('issuer', '')}")
    # A redirect URI no client may have: if registration were open, the request would fail
    # validation and be rolled back, so the probe never leaves a client behind.
    status, _, _ = g.http(f"{g.realm}/clients-registrations/openid-connect",
                          json.dumps({"client_name": "platform-acceptance", "redirect_uris": ["javascript:void(0)"],
                                      "grant_types": ["authorization_code"], "response_types": ["code"],
                                      "token_endpoint_auth_method": "none"}),
                          {"content-type": "application/json"}, "POST")
    g.check("anonymous client registration -> refused", status in (401, 403), str(status))
    redirect = "http://localhost:53682/callback"
    verifier = secrets.token_urlsafe(48)
    # The scopes MCP clients ask for; the identity provider refuses the request if one is missing.
    query = {"response_type": "code", "client_id": "mcp-clients", "redirect_uri": redirect,
             "scope": "openid mcp offline_access", "state": secrets.token_urlsafe(8), "resource": g.mcp,
             "code_challenge_method": "S256",
             "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()}
    authorize = f"{g.realm}/protocol/openid-connect/auth?"
    status, _, body = g.http(authorize + urllib.parse.urlencode(query))
    g.check("authorize with PKCE -> sign-in form", status == 200 and 'id="kc-form-login"' in body, str(status))
    no_pkce = {k: v for k, v in query.items() if not k.startswith("code_challenge")}
    status, hdrs, _ = g.http(authorize + urllib.parse.urlencode(no_pkce))
    g.check("authorize without PKCE -> refused",
            status == 400 or "error=invalid_request" in hdrs.get("location", ""), str(status))
    for bad in ("https://attacker.example.invalid/cb", "http://localhost:1@attacker.example.invalid/cb",
                "http://localhost:80.attacker.example.invalid/"):
        status, _, _ = g.http(authorize + urllib.parse.urlencode(dict(query, redirect_uri=bad)))
        g.check(f"redirect_uri {bad} -> refused", status == 400, str(status))


def let_through(g):
    """A valid token lists the tools and calls one."""
    good = g.token("mcp-smoke")
    g.check("tokens carry sub and the gateway audience", bool(claims(good).get("sub")) and g.mcp in audiences(good))
    status, hdrs, reply = g.rpc(good, "initialize", INIT)
    session = hdrs.get("mcp-session-id")
    g.check("valid token -> initialize",
            answered(status, reply) and "protocolVersion" in reply["result"], str(status))
    g.rpc(good, "notifications/initialized", session=session, msg_id=None)
    status, _, reply = g.rpc(good, "tools/list", {}, session=session, msg_id=2)
    names = [t.get("name") for t in reply["result"].get("tools", [])] if answered(status, reply) else []
    g.check("valid token -> tools/list", "echo" in names, f"{status} {len(names)} tools")
    status, _, reply = g.rpc(good, "tools/call", {"name": "echo", "arguments": {"message": "acceptance"}},
                             session=session, msg_id=3)
    text = tool_text(reply) if answered(status, reply) else None
    g.check("valid token -> tools/call echo", text is not None and "acceptance" in text, str(status))
    # The test server's one outbound fetch is limited to a name that never resolves; this one is
    # outside it and never resolves either, so nothing leaves the cluster whatever the answer.
    status, _, reply = g.rpc(good, "tools/call", {"name": "gzip-file-as-resource", "arguments": {
        "name": "x.gz", "data": "https://denied.invalid/"}}, session=session, msg_id=4)
    g.check("test server refuses to fetch outside its allowed domains",
            "not in the allowed domains" in json.dumps(reply or {}), str(status))


# The words of the mcp-test module's refusal of a tool marked for approval (decisions 0021 and 0022).
APPROVAL_REFUSAL = "needs a fresh sign-in: sign in again (OpenID Connect prompt=login)"


def approval_refused(status, reply):
    """A refusal of a tool marked for approval: a JSON-RPC error or a tool error naming it."""
    if status != 200 or not isinstance(reply, dict):
        return False
    error, result = reply.get("error"), reply.get("result")
    if isinstance(error, dict):
        guidance = str(error.get("message", ""))
    elif isinstance(result, dict) and result.get("isError"):
        guidance = "\n".join(str(c.get("text", "")) for c in result.get("content", []) if isinstance(c, dict))
    else:
        return False
    return APPROVAL_REFUSAL in guidance and "max_age=0" not in guidance


def approval(g):
    """The test server's get-env is marked for approval: it stays listed, and a token without
    auth_time (a service account's, like mcp-smoke's) is refused it while echo is still served in
    the same session. A fresh sign-in needs a person, so this check cannot show the approval."""
    tok = g.token("mcp-smoke")
    no_auth_time = "auth_time" not in claims(tok)
    _, hdrs, _ = g.rpc(tok, "initialize", INIT)
    session = hdrs.get("mcp-session-id")
    g.rpc(tok, "notifications/initialized", session=session, msg_id=None)
    status, _, reply = g.rpc(tok, "tools/list", {}, session=session, msg_id=2)
    names = [t.get("name") for t in reply["result"].get("tools", [])] if answered(status, reply) else []
    g.check("a tool marked for approval stays listed", "get-env" in names, f"{status} {len(names)} tools")
    status, _, reply = g.rpc(tok, "tools/call", {"name": "get-env", "arguments": {}}, session=session, msg_id=3)
    refused = approval_refused(status, reply)
    _, _, echoed = g.rpc(tok, "tools/call", {"name": "echo", "arguments": {"message": "approval"}},
                         session=session, msg_id=4)
    control = "approval" in (tool_text(echoed) or "")
    g.check("tool marked for approval without a fresh sign-in -> refused", no_auth_time and refused and control,
            f"{status}, {'refused' if refused else 'not refused'}, control {'served' if control else 'not served'}"
            f"{'' if no_auth_time else ', but the token has auth_time'}")


PERSON = ("APPROVAL_COMPANY", "APPROVAL_USERNAME", "APPROVAL_PASSWORD")


def exchange(g, form):
    """Treat undecodable replies as failed checks, without reporting the response body."""
    try:
        status, _, body = g.http(f"{g.realm}/protocol/openid-connect/token", form)
    except UnicodeDecodeError:
        return None, "invalid response encoding"
    return token_reply(status, body), f"HTTP {status}"


def token_reply(status, body):
    """Only keep the fields needed by the acceptance checks. Never log the response."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if status != 200 or not isinstance(data, dict):
        return None
    access = data.get("access_token")
    if not isinstance(access, str) or not access:
        return None
    try:
        if len(access.split(".")) != 3 or not isinstance(claims(access), dict):
            return None
    except (ValueError, IndexError):
        return None
    return access, data.get("refresh_token")


def person_sign_in(g, fetch, company, username, password, issuer):
    """A person's sign-in at their company through the mcp realm, as a client starts it after a
    refusal: PKCE, the company as kc_idp_hint and prompt=login. Returns (the realms whose sign-in form
    was shown, the token pair or None, what went wrong)."""
    redirect = "http://localhost:53682/callback"
    verifier = secrets.token_urlsafe(48)
    query = {"response_type": "code", "client_id": "mcp-clients", "redirect_uri": redirect,
             "scope": "openid mcp", "state": secrets.token_urlsafe(8), "resource": g.mcp,
             "kc_idp_hint": company, "prompt": "login", "code_challenge_method": "S256",
             "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()}
    url, form, shown = f"{g.realm}/protocol/openid-connect/auth?" + urllib.parse.urlencode(query), None, []
    for _ in range(20):
        status, hdrs, body = fetch(url, form)
        form_sent, form = form is not None, None
        if status in (301, 302, 303, 307) and hdrs.get("location"):
            url = urllib.parse.urljoin(url, hdrs["location"])
            if url.startswith(redirect):
                code = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("code", [None])[0]
                if not code:
                    return shown, None, "no code at the end of sign-in"
                pair, detail = exchange(g, {
                    "grant_type": "authorization_code", "client_id": "mcp-clients", "code": code,
                    "redirect_uri": redirect, "code_verifier": verifier, "resource": g.mcp})
                return shown, pair, "" if pair else f"no token: {detail}"
            continue
        login = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', body or "") if status == 200 else None
        if not login:
            return shown, None, f"HTTP {status} at {url.split('?')[0]}, not a sign-in form"
        if form_sent:
            return shown, None, "the sign-in form came back (wrong username or password?)"
        url = html.unescape(login.group(1))
        action = urllib.parse.urlsplit(url)
        form_path = action._replace(query="", fragment="").geturl()
        if not form_path.startswith(issuer + "/login-actions/"):
            return shown, None, "unexpected sign-in provider"
        shown.append(issuer)
        form = {"username": username, "password": password}
    return shown, None, "too many steps"


def check_expired_approval(g, original, refresh, signed_at, window):
    """Use a newly issued access token after the original approval has expired."""
    label = "refresh preserves auth_time and expired approval is refused"
    if not isinstance(refresh, str) or not refresh:
        g.check(label, False, "no refresh token")
        return
    g.sleep(max(0, signed_at + window + 1 - g.clock()))
    pair, detail = exchange(g, {
        "grant_type": "refresh_token", "client_id": "mcp-clients", "refresh_token": refresh,
        "resource": g.mcp})
    if not pair:
        g.check(label, False, f"refresh failed, {detail}")
        return
    tok, _ = pair
    if tok == original:
        g.check(label, False, "refresh did not issue a new access token")
        return
    renewed = claims(tok)
    now = g.clock()
    if (renewed.get("auth_time") != signed_at or now <= signed_at + window
            or not isinstance(renewed.get("exp"), int) or renewed["exp"] <= now):
        g.check(label, False, "expected a valid token with the original, expired approval")
        return
    _, hdrs, _ = g.rpc(tok, "initialize", INIT)
    session = hdrs.get("mcp-session-id")
    g.rpc(tok, "notifications/initialized", session=session, msg_id=None)
    status, _, reply = g.rpc(tok, "tools/call", {"name": "get-env", "arguments": {}}, session=session, msg_id=2)
    refused = approval_refused(status, reply)
    status, _, echoed = g.rpc(tok, "tools/call", {"name": "echo", "arguments": {"message": "approval"}},
                              session=session, msg_id=3)
    control = answered(status, echoed) and "approval" in (tool_text(echoed) or "")
    g.check(label, refused and control, f"marked tool refused={refused}, echo served={control}")


def approval_with_sign_in(g, person, window=None, issuer=None):
    """A fresh sign-in at a company is served the tool marked for approval, and a second sign-in with
    prompt=login makes the company ask again. `person` is (company, username, password) of a test user
    at a linked company; the password is never printed."""
    if not all(person):
        names = ", ".join(PERSON)
        print(f"NOT RUN  fresh sign-in -> tool marked for approval served (set {names} for a test user)")
        g.not_run.append("fresh sign-in")
        return
    company, username, password = person
    fetch = g.browser()
    issuer = issuer or g.realm.rsplit("/", 1)[0] + "/" + company
    shown, pair, why = person_sign_in(g, fetch, company, username, password, issuer)
    tok = pair[0] if pair else None
    signed_at = claims(tok).get("auth_time") if tok else None
    recent = type(signed_at) is int and abs(g.clock() - signed_at) <= 60
    served = control = False
    if tok:
        _, hdrs, _ = g.rpc(tok, "initialize", INIT)
        session = hdrs.get("mcp-session-id")
        g.rpc(tok, "notifications/initialized", session=session, msg_id=None)
        status, _, reply = g.rpc(tok, "tools/call", {"name": "get-env", "arguments": {}}, session=session, msg_id=2)
        if answered(status, reply):
            result = reply["result"]
            content = result.get("content")
            served = (not result.get("isError") and isinstance(content, list)
                      and any(isinstance(c, dict) and c.get("type") == "text"
                              and isinstance(c.get("text"), str) and c["text"].strip() for c in content))
        status, _, echoed = g.rpc(tok, "tools/call", {"name": "echo", "arguments": {"message": "approval"}},
                                  session=session, msg_id=3)
        control = answered(status, echoed) and "approval" in (tool_text(echoed) or "")
    g.check("fresh sign-in -> tool marked for approval served", tok and recent and served and control,
            why or f"signed in at {company} ({', '.join(shown)}), auth_time {'recent' if recent else 'missing or old'}, "
            f"{'served' if served else 'refused'}, control {'served' if control else 'not served'}")
    # Ask again while the browser session is still recent. auth_time counts whole seconds.
    g.sleep(1.5)
    again, pair2, why = person_sign_in(g, fetch, company, username, password, issuer)
    tok2 = pair2[0] if pair2 else None
    signed_again = claims(tok2).get("auth_time") if tok2 else None
    later = (type(signed_at) is int and type(signed_again) is int and signed_again > signed_at
             and abs(g.clock() - signed_again) <= 60)
    g.check(f"prompt=login -> {company} asks again", issuer in again and later,
            why or f"forms shown {again or 'none'}, auth_time {'renewed' if later else 'not renewed'}")
    if window is not None and issuer in again and later:
        check_expired_approval(g, tok2, pair2[1], signed_again, window)


def refuse(g, expiry_wait):
    """Wrong audience, a broken signature, alg none and an expired token. Each refusal is checked on
    a token that has the one fault it names, and is followed by a fresh good token that must still
    be served, so an outage cannot pass as a refusal."""
    def refused(name, tok, precondition=True, why=""):
        status, _, _ = g.rpc(tok, "initialize", INIT)
        control = answered(*g.rpc(g.token("mcp-smoke"), "initialize", INIT)[::2])
        g.check(name, precondition and status == 401 and control,
                f"{status}, control {'served' if control else 'not served'}{'' if precondition else ', ' + why}")

    noaud = g.token("mcp-smoke-noaud")
    refused("token without the gateway audience -> 401", noaud,
            g.mcp not in audiences(noaud), "but the token has the gateway audience")
    head, payload, sig = g.token("mcp-smoke").split(".")
    refused("token with a wrong signature -> 401",
            f"{head}.{payload}.{sig[:-6]}{'A' * 6 if not sig.endswith('A' * 6) else 'B' * 6}")
    refused("alg none -> 401", unsigned(f"{head}.{payload}.{sig}"))
    old = g.token("mcp-smoke")
    served_before = answered(*g.rpc(old, "initialize", INIT)[::2])
    g.sleep(expiry_wait)
    expired_for = int(g.clock() - claims(old).get("exp", g.clock()))
    refused(f"token used {expiry_wait} s later -> 401", old, served_before and expired_for > 0,
            f"but it was {'not served before the wait' if not served_before else 'not expired yet'}")


def refusal(status, reply):
    """The rate-limit refusal a call got, as (retry seconds, limit), or None if it is not one: HTTP
    200 with JSON-RPC error -32003 and a whole retryAfterSeconds of 0 or more."""
    error = reply.get("error") if isinstance(reply, dict) else None
    data = error.get("data") if isinstance(error, dict) else None
    retry = data.get("retryAfterSeconds") if isinstance(data, dict) else None
    if status != 200 or type(retry) is not int or retry < 0 or error.get("code") != -32003:
        return None
    return retry, data.get("limit")


def limits(g, lim, rounds=None, seconds=LIMIT_SECONDS):
    """A body larger than message_bytes is refused with 413. One user's calls past the limit and its
    burst are refused with a JSON-RPC error that says when to retry, and the user is served again
    once that time has passed. Each refusal is followed by a call that must be served. Returns the
    last token, which that served call used."""
    good = g.token("mcp-smoke")
    try:
        status = g.rpc(good, "tools/list", {"pad": "x" * (lim["message_bytes"] + 1)}, msg_id=9)[0]
    except (OSError, http.client.HTTPException) as err:
        status = f"connection closed before an answer ({type(err).__name__})"
    control = answered(*g.rpc(good, "initialize", INIT)[::2])
    g.check("request larger than message_bytes -> 413", status == 413 and control,
            f"{status}, control {'served' if control else 'not served'}")
    # One call at a time, for at most `seconds`: a replica's bucket refuses calls that come faster
    # than it refills, and the shared count those past a minute's calls plus one burst, so a client
    # faster than user_requests_per_second + user_burst / 60 is refused within two minutes.
    per_minute = lim["user_requests_per_second"] * 60 + lim["user_burst"]
    started, served, got, reply = g.clock(), 0, None, None
    while g.clock() - started < seconds and (rounds is None or served < rounds):
        if claims(good).get("exp", 0) - g.clock() < 3:
            good = g.token("mcp-smoke")
        status, _, reply = g.rpc(good, "initialize", INIT)
        if answered(status, reply):
            served += 1
            continue
        got = refusal(status, reply)
        break
    if got:
        which = "the shared count" if got[1] == per_minute else "a replica's bucket"
        detail = f"served {served} first, then refused by {which}, retry after {got[0]}s"
    elif reply is None or answered(status, reply):
        detail = (f"served {served} first, then no refusal; calls must come faster than user_requests_per_second"
                  " + user_burst / 60 a second")
    else:
        detail = f"served {served} first, then {status} {str(reply)[:200]}"
    g.check("calls past the user's limit and burst -> rate limit error", got is not None and served >= lim["user_burst"],
            detail)
    # A replica's bucket refills within seconds; the shared count when its minute turns.
    g.sleep(min(got[0], MAX_RETRY) + 1 if got else 2)
    good = g.token("mcp-smoke")
    control = answered(*g.rpc(good, "initialize", INIT)[::2])
    g.check("served again after the retry time", got is not None and control,
            f"{'served' if control else 'not served'}{f' after {got[0]}s' if got else ''}")
    return good


def shared_count(g, lim, url, good):
    """The gateway charges the user's shared count: the ratelimit service's count for the acceptance
    client drops by two between two questions with a served call between them (that call and the
    second question), with the settings' limit. Asking spends that client's own count only."""
    per_minute = lim["user_requests_per_second"] * 60 + lim["user_burst"]
    body = json.dumps({"domain": "mcp", "descriptors": [{"entries": [{"key": "user", "value": claims(good).get("sub")}]}]})

    def left():
        """What remains of the client's window, or why it cannot be read."""
        try:
            status, _, text = g.http(url + "/json", body, {"content-type": "application/json"}, "POST")
            found = json.loads(text)["statuses"][0]
        except (OSError, ValueError, KeyError, IndexError, TypeError, http.client.HTTPException) as err:
            return None, f"{url}/json: cannot read it ({type(err).__name__})"
        limit = found.get("currentLimit") if isinstance(found, dict) else None
        count = found.get("limitRemaining", 0) if isinstance(found, dict) else None
        # A spent window answers 429 OVER_LIMIT: nothing left, as for the last call of a window.
        if status == 429 and isinstance(found, dict) and found.get("code") == "OVER_LIMIT":
            status = 200
        if status != 200 or limit != {"requestsPerUnit": per_minute, "unit": "MINUTE"} or type(count) is not int \
                or not 0 <= count < per_minute:
            return None, f"HTTP {status}: {str(found)[:160]}"
        return count, ""

    detail = "no answer"
    # The window may turn between the questions: then ask again, at most three times.
    for _ in range(3):
        before, detail = left()
        if before is None:
            break
        if before < 2:
            # Too little left for the call and the second question: wait for the next window.
            detail = f"{before} of {per_minute} left before the call"
            g.sleep(MAX_RETRY + 1)
            continue
        if claims(good).get("exp", 0) - g.clock() < 3:
            good = g.token("mcp-smoke")
        if not answered(*g.rpc(good, "initialize", INIT)[::2]):
            detail = "the call between the questions was not served"
            continue
        after, detail = left()
        if after is None:
            break
        if after == before - 2:
            g.check("the gateway charges the user's shared count", True, f"{before} then {after} of {per_minute} left")
            return
        detail = f"{before} then {after} of {per_minute} left around a served call"
        # A drop of one to a whole window less two is either a window that turned after the first
        # question (the call charged) or one that began with it (the call did not): ask again.
        # Any other drop is a wrong count; a rise, a window that turned between call and question.
        if after < before and after != per_minute - 2:
            break
    g.check("the gateway charges the user's shared count", False, detail)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--domain", help="the platform's domain (default: the settings)")
    # Tokens of mcp-smoke live 10 s; the gateway allows some clock skew past that.
    ap.add_argument("--expiry-wait", type=int, default=75, help="seconds before reusing a 10 s token")
    for key, flag in LIMIT_FLAGS.items():
        ap.add_argument(flag, dest=key, type=int, help=f"limits.{key} (default: the settings)")
    ap.add_argument("--ratelimit-url", default=os.environ.get("RATELIMIT_URL", "http://127.0.0.1:8080"),
                    help="the ratelimit service's HTTP port, from a port-forward")
    ap.add_argument("--approval-window", type=int, help="full sign-in check with the installed approval.max_age")
    ap.add_argument("--company-issuer", help="expected test company Keycloak realm URL")
    args = ap.parse_args(argv)
    if args.approval_window is not None:
        if not 60 <= args.approval_window <= 3600:
            ap.error("--approval-window must be between 60 and 3600 seconds")
        if not args.company_issuer or not all(os.environ.get(k) for k in PERSON):
            ap.error("full approval needs --company-issuer and all three APPROVAL_* settings")
    if args.company_issuer:
        issuer = urllib.parse.urlsplit(args.company_issuer)
        if (issuer.scheme != "https" or not issuer.hostname or issuer.username is not None
                or issuer.query or issuer.fragment or not re.fullmatch(r".*/realms/[^/]+", issuer.path)):
            ap.error("--company-issuer must be an HTTPS Keycloak realm URL")
    secret = os.environ.get("MCP_SMOKE_SECRET") or sys.exit("set MCP_SMOKE_SECRET")
    lim = limits_from(args)
    g = Gateway(domain_from(args), secret, os.environ.get("CA_FILE"))
    if args.company_issuer == g.realm:
        ap.error("the company issuer must differ from the platform realm")
    discovery(g)
    sign_in(g)
    let_through(g)
    approval(g)
    approval_with_sign_in(g, tuple(os.environ.get(k) for k in PERSON), args.approval_window, args.company_issuer)
    refuse(g, args.expiry_wait)
    good = limits(g, lim)
    shared_count(g, lim, args.ratelimit_url.rstrip("/"), good)
    not_run = f" ({len(g.not_run)} not run: {', '.join(g.not_run)})" if g.not_run else ""
    print(f"\n{sum(g.results)}/{len(g.results)} passed{not_run}")
    return 0 if all(g.results) and not (args.approval_window and g.not_run) else 1


if __name__ == "__main__":
    sys.exit(main())
