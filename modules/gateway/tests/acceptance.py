#!/usr/bin/env python3
"""The gateway's acceptance check: what it must let through and what it must refuse.

Run it against an installed platform with the identity, gateway and mcp-test modules enabled:

  MCP_SMOKE_SECRET=<the keycloak-admin Secret's smoke-client-secret> \\
    python modules/gateway/tests/acceptance.py [--domain DOMAIN]

The domain comes from --domain, else PLATFORM_DOMAIN, else cluster.domain in
config/platform.local.toml; the limits from --user-requests, --user-burst and --message-bytes, else
[limits] there. MCP_URL and AUTH_URL override the hosts it derives from it (mcp.DOMAIN,
auth.DOMAIN); CA_FILE adds a CA bundle for a local certificate authority. Standard library only;
it changes nothing in the identity provider or the cluster. Exit 0 when every check passes.
"""
import argparse
import base64
import hashlib
import http.client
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
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirect)
        self.results = []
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


def limits(g, lim, rounds=None):
    """A body larger than message_bytes is refused with 413. One user's calls past the limit and its
    burst are refused with a JSON-RPC error that says when to retry, and the user is served again
    once the bucket refills. Each refusal is followed by a call that must be served."""
    good = g.token("mcp-smoke")
    try:
        status = g.rpc(good, "tools/list", {"pad": "x" * (lim["message_bytes"] + 1)}, msg_id=9)[0]
    except (OSError, http.client.HTTPException) as err:
        status = f"connection closed before an answer ({type(err).__name__})"
    control = answered(*g.rpc(good, "initialize", INIT)[::2])
    g.check("request larger than message_bytes -> 413", status == 413 and control,
            f"{status}, control {'served' if control else 'not served'}")
    # One call at a time: the bucket empties only if they come faster than it refills, which is
    # user_requests_per_second times the number of gateway replicas, each keeping its own bucket.
    rounds = rounds or 4 * (lim["user_requests_per_second"] + lim["user_burst"]) + 200
    served, error = 0, None
    for _ in range(rounds):
        if claims(good).get("exp", 0) - g.clock() < 3:
            good = g.token("mcp-smoke")
        status, _, reply = g.rpc(good, "initialize", INIT)
        if answered(status, reply):
            served += 1
            continue
        error = (reply or {}).get("error") if isinstance(reply, dict) else None
        break
    data = (error or {}).get("data") or {}
    g.check("calls past the user's limit and burst -> rate limit error",
            isinstance(error, dict) and error.get("code") == -32003 and isinstance(data.get("retryAfterSeconds"), int)
            and served >= lim["user_burst"],
            f"served {served} first, then {error if error else f'no refusal in {rounds} calls; they must come faster than user_requests_per_second times the gateway replicas'}")
    g.sleep(2)
    control = answered(*g.rpc(g.token("mcp-smoke"), "initialize", INIT)[::2])
    g.check("served again once the bucket refills", error is not None and control,
            "served" if control else "not served")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--domain", help="the platform's domain (default: the settings)")
    # Tokens of mcp-smoke live 10 s; the gateway allows some clock skew past that.
    ap.add_argument("--expiry-wait", type=int, default=75, help="seconds before reusing a 10 s token")
    for key, flag in LIMIT_FLAGS.items():
        ap.add_argument(flag, dest=key, type=int, help=f"limits.{key} (default: the settings)")
    args = ap.parse_args(argv)
    secret = os.environ.get("MCP_SMOKE_SECRET") or sys.exit("set MCP_SMOKE_SECRET")
    lim = limits_from(args)
    g = Gateway(domain_from(args), secret, os.environ.get("CA_FILE"))
    discovery(g)
    sign_in(g)
    let_through(g)
    refuse(g, args.expiry_wait)
    limits(g, lim)
    print(f"\n{sum(g.results)}/{len(g.results)} passed")
    return 0 if all(g.results) else 1


if __name__ == "__main__":
    sys.exit(main())
