"""Checks that the platform hands a company's sign-in to that company, from outside the cluster,
without signing anyone in (no credentials needed):

- a sign-in to the mcp realm with kc_idp_hint=<company> is redirected to the realm's broker
  endpoint for that company, and from there to the authorization endpoint the company's discovery
  document names (at its issuer, which must match);
- that redirect asks for an authorization code for the given client, with the mcp realm's broker
  endpoint for this company as its redirect URI, PKCE (S256) and a state, each given once, and
  keeps any parameters the company's endpoint itself carries;
- the company's authorization endpoint answers that request: a page (200), or a redirect to
  somewhere other than back to the broker. A provider that refuses the client or the redirect URI
  answers 400, or sends the browser back to the broker with an error; both fail. A 200 shows the
  endpoint answered, not that a sign-in would succeed.

Usage: python modules/identity/tests/broker.py --domain DOMAIN --company NAME --issuer URL
       --client-id ID [--ca-file platform-ca.crt] [--address IP]
--ca-file adds a CA to the trusted roots (the platform's local CA on the local profile).
--address connects to that IP for the platform's own hosts (DOMAIN and its subdomains), for a
workstation whose DNS does not resolve them, directly, never through a proxy the environment sets;
other hosts use that proxy as usual. Exit 0 when every check passes, 1 otherwise.
"""
import argparse
import base64
import hashlib
import http.client
import http.cookiejar
import json
import secrets
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

REALM = "mcp"
# The public client every MCP client signs in with; it accepts any port on localhost.
CLIENT = "mcp-clients"
REDIRECT = "http://localhost:1/callback"
REDIRECTS = (301, 302, 303, 307, 308)


class Failed(Exception):
    pass


def base(url):
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def params(url):
    """A URL's query, blank values and repeats included: {name: [values]}."""
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query, keep_blank_values=True)


def resolve(url, location):
    """Location, made absolute against url; None when there is none or it cannot be read."""
    if not location:
        return None
    try:
        out = urllib.parse.urljoin(url, location)
        base(out)
        return out
    except ValueError:
        return None


def absolute(url):
    """An absolute https URL that can be read."""
    try:
        p = urllib.parse.urlsplit(url)
        base(url)
        return p.scheme == "https" and bool(p.hostname)
    except ValueError:
        return False


def check(fetch, domain, company, issuer, client_id, *, prompt_login=False):
    """Each check as (name, passed, detail). `fetch(url)` returns (status, Location or None, body)
    and keeps cookies between calls; it raises Failed when the request cannot be made."""
    results = []
    auth = f"https://auth.{domain}"
    broker = f"{auth}/realms/{REALM}/broker/{company}"

    status, _, body = fetch(issuer.rstrip("/") + "/.well-known/openid-configuration")
    try:
        meta = json.loads(body) if status == 200 else None
    except (ValueError, RecursionError):
        meta = None
    endpoint = meta.get("authorization_endpoint") if isinstance(meta, dict) else None
    ok = (isinstance(meta, dict) and meta.get("issuer") == issuer and isinstance(endpoint, str)
          and absolute(endpoint))
    results.append(("company discovery", ok, f"authorization endpoint {endpoint}" if ok else
                    f"HTTP {status}, issuer {meta.get('issuer') if isinstance(meta, dict) else None!r}, "
                    f"not {issuer!r} with an authorization endpoint"))
    if not ok:
        return results

    challenge = base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode()
    # These are separate requests. An approval must never include a zero-second age limit.
    request = {"prompt": "login"} if prompt_login else {"max_age": "0"}
    start = f"{auth}/realms/{REALM}/protocol/openid-connect/auth?" + urllib.parse.urlencode({
        "client_id": CLIENT, "redirect_uri": REDIRECT, "response_type": "code", "scope": "openid",
        "code_challenge": challenge, "code_challenge_method": "S256", "state": secrets.token_urlsafe(12),
        "kc_idp_hint": company, **request})
    status, location, _ = fetch(start)
    first = resolve(start, location)
    ok = status in REDIRECTS and first is not None and base(first) == f"{broker}/login"
    results.append((f"{REALM} sends {company} to its broker", ok,
                    f"to {base(first)}" if ok else f"HTTP {status} to {first and base(first)}, "
                    f"not {broker}/login (is the link enabled?)"))
    if not ok:
        return results

    status, location, _ = fetch(first)
    target = resolve(first, location)
    ok = status in REDIRECTS and target is not None and base(target) == base(endpoint)
    results.append((f"broker sends to {company}'s authorization endpoint", ok,
                    base(endpoint) if ok else f"HTTP {status} to {target and base(target)}, not {base(endpoint)}"))
    if not ok:
        return results

    query = params(target)
    one = {k: v[0] for k, v in query.items() if len(v) == 1}
    wanted = {"client_id": client_id, "redirect_uri": f"{broker}/endpoint", "response_type": "code",
              "code_challenge_method": "S256", **request}
    wrong = [f"{k}={one.get(k)!r}, not {v!r}" for k, v in wanted.items() if one.get(k) != v]
    if prompt_login and "max_age" in query:
        wrong.append("unexpected max_age on the login prompt")
    wrong += [f"no {k}" for k in ("code_challenge", "state") if not one.get(k)]
    if "openid" not in one.get("scope", "").split():
        wrong.append(f"scope {one.get('scope')!r} without openid")
    # The endpoint's own parameters (a tenant, say) must survive.
    wrong += [f"{k} not kept from the endpoint" for k, v in params(endpoint).items() if query.get(k) != v]
    results.append(("authorization request", not wrong, "; ".join(wrong) or
                    f"client {client_id}, redirect {broker}/endpoint, PKCE S256"))

    status, location, _ = fetch(target)
    back = resolve(target, location)
    if status == 200:
        ok, detail = True, "HTTP 200"
    elif status not in REDIRECTS:
        ok, detail = False, f"HTTP {status}"
    elif back is None:
        ok, detail = False, f"HTTP {status} " + ("to a Location that cannot be read" if location else "without a Location")
    elif base(back) != f"{broker}/endpoint":
        ok, detail = True, f"HTTP {status} to {base(back)}"
    else:
        error = params(back).get("error", ["none"])[0]
        ok, detail = False, f"sent back to the broker without a sign-in (error {error!r})"
    results.append((f"{company} accepts the request", ok, detail))
    return results


def fetcher(cafile, address, domain):
    """fetch(url) over HTTPS with cookies, trusting the default roots and cafile, and connecting to
    `address` for the platform's own hosts."""
    context = ssl.create_default_context()
    if cafile:
        context.load_verify_locations(cafile=cafile)

    class Connection(http.client.HTTPSConnection):
        def connect(self):
            if address and (self.host == domain or self.host.endswith("." + domain)):
                port = self.port
                self._create_connection = lambda _, *a, **k: socket.create_connection((address, port), *a, **k)
            super().connect()

    class Handler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Connection, req, context=context)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        # Each redirect comes back to the caller as it is; urllib would parse Location first.
        def no_redirect(self, *args):
            return None
        http_error_301 = http_error_302 = http_error_303 = http_error_307 = http_error_308 = no_redirect

    class Proxy(urllib.request.ProxyHandler):
        # A host --address covers is reached at that address, never through a proxy.
        def proxy_open(self, req, proxy, type):
            if address and (req.host.split(":")[0] == domain or req.host.split(":")[0].endswith("." + domain)):
                return None
            return super().proxy_open(req, proxy, type)

    opener = urllib.request.build_opener(Proxy(), Handler(), NoRedirect(),
                                         urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def fetch(url):
        if urllib.parse.urlsplit(url).scheme != "https":
            raise Failed(f"{url}: not https")
        try:
            try:
                r = opener.open(url, timeout=30)
            except urllib.error.HTTPError as e:
                r = e  # an answer all the same; read it under the same guard
            with r:
                return r.status, r.headers.get("Location"), r.read().decode(errors="replace")
        except (OSError, http.client.HTTPException) as e:
            raise Failed(f"{base(url)}: {e}")
    return fetch


def main(argv=None, fetch=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--domain", required=True, help="the platform's domain (auth.<domain> is the issuer host)")
    parser.add_argument("--company", required=True, help="the company, as linked")
    parser.add_argument("--issuer", required=True, help="the company's issuer URL, as linked")
    parser.add_argument("--client-id", required=True, help="the platform's client at the company")
    parser.add_argument("--ca-file", help="a CA certificate (PEM) to trust besides the default roots")
    parser.add_argument("--address", help="connect to this IP for the platform's own hosts")
    args = parser.parse_args(argv)
    try:
        fetch = fetch or fetcher(args.ca_file, args.address, args.domain)
        results = check(fetch, args.domain, args.company, args.issuer, args.client_id)
        if results and all(passed for _, passed, _ in results):
            prompt = check(fetch, args.domain, args.company, args.issuer, args.client_id, prompt_login=True)
            results.extend((f"prompt=login {name}", passed, detail) for name, passed, detail in prompt)
    except (Failed, OSError, ssl.SSLError) as e:
        print(f"FAIL {e}")
        return 1
    for name, passed, detail in results:
        print(f"{'ok  ' if passed else 'FAIL'} {name}: {detail}")
    return 0 if results and all(passed for _, passed, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
