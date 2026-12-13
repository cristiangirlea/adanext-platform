#!/usr/bin/env python3
"""The dashboards module's acceptance check: Grafana lets no one in without the identity module,
and a signed-in operator sees each data source answer and each provisioned dashboard load.

Run it against an installed platform with the dashboards module enabled, after the client tool
(admin/client.py apply):

  GRAFANA_SESSION=<the grafana_session cookie of a signed-in operator> \\
    python modules/dashboards/tests/acceptance.py [--domain DOMAIN]

Signed out, it checks that every page sends the browser to the identity module's sign-in, with
PKCE and Grafana's exact redirect address, and that Grafana refuses anonymous calls, local
passwords and the image's default administrator; with GRAFANA_ADMIN_PASSWORD (the Secret's
admin-password, read without printing it) it also tries the module's own administrator. With
GRAFANA_SESSION (copy it from the browser after signing in as an operator who holds a role on the
client `grafana`), it also checks each data source and each dashboard through Grafana, and that
the log store answers Grafana only on its read-only query port. Without it, pass
--signed-out-only; that run checks less, and says so.

The domain comes from --domain, else PLATFORM_DOMAIN, else cluster.domain in
config/platform.local.toml. GRAFANA_URL and AUTH_URL override the hosts it derives from it
(grafana.DOMAIN, auth.DOMAIN); CA_FILE adds a CA bundle for a local certificate authority. Standard
library only; it changes nothing. The session cookie is never printed. Exit 0 when every check
passes.
"""
import argparse
import base64
import json
import os
import ssl
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DATASOURCES = ("metrics", "logs", "traces")
DASHBOARDS = ("platform-gateway", "platform-health")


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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Answer every redirect as the response itself (http_error_30x, not redirect_request, which
    # runs after urllib has already parsed and checked the Location header).
    def http_error_302(self, req, fp, code, msg, headers):
        return fp
    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class Grafana:
    def __init__(self, domain, ca_file, session):
        self.url = os.environ.get("GRAFANA_URL", f"https://grafana.{domain}").rstrip("/")
        self.auth = os.environ.get("AUTH_URL", f"https://auth.{domain}").rstrip("/")
        self.session = session
        ctx = ssl.create_default_context(cafile=ca_file)
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _NoRedirect)
        self.results = []

    def request(self, path, method="GET", body=None, headers=None, session=False):
        headers = dict(headers or {})
        if session:
            headers["Cookie"] = f"grafana_session={self.session}"
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=30) as r:
                return r.status, headers_of(r.headers), r.read()
        except urllib.error.HTTPError as e:
            status, head = e.code, headers_of(e.headers)
            try:
                text = e.read()
            except OSError:
                text = b""
            return status, head, text
        except (urllib.error.URLError, OSError) as e:
            return None, {}, str(e).encode()

    def result(self, ok, label, detail=""):
        self.results.append(bool(ok))
        print(f"{'PASS' if ok else 'FAIL'} {label}" + ("" if ok else f" ({detail})"))


def headers_of(message):
    """The response's headers, every Set-Cookie kept, whatever its case (one per line)."""
    out = {k: v for k, v in message.items() if k.lower() != "set-cookie"}
    out["Set-Cookie"] = "\n".join(v for k, v in message.items() if k.lower() == "set-cookie")
    return out


def header(headers, name):
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return ""


def as_json(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def signed_out(g):
    status, _, body = g.request("/api/health")
    health = as_json(body) or {}
    g.result(status == 200 and health.get("database") == "ok", "Grafana is up, its database ok",
             f"status {status}" if status else f"not reachable: {body.decode(errors='replace')[:200]}")
    if status is None:
        return False

    status, head, _ = g.request("/")
    g.result(status in (301, 302) and urllib.parse.urlsplit(header(head, "Location")).path.endswith("/login"),
             "a page without a session -> sign-in", f"status {status}, location {header(head, 'Location')!r}")

    # Grafana sends /login to its own /login/generic_oauth first, which sends the browser on.
    status, head, _ = g.request("/login")
    location = header(head, "Location")
    for _ in range(3):
        target = urllib.parse.urljoin(g.url + "/login", location)
        if status not in (301, 302, 303, 307, 308) or not target.startswith(g.url + "/"):
            break
        status, head, _ = g.request(target[len(g.url):])
        location = header(head, "Location")
    parts = urllib.parse.urlsplit(location)
    q = urllib.parse.parse_qs(parts.query)
    want_auth = urllib.parse.urlsplit(g.auth + "/realms/mcp/protocol/openid-connect/auth")
    g.result(status in (301, 302) and (parts.scheme, parts.netloc, parts.path)
             == (want_auth.scheme, want_auth.netloc, want_auth.path),
             "the sign-in page -> the identity module's mcp realm",
             f"status {status}, location {parts.scheme}://{parts.netloc}{parts.path}")
    g.result(q.get("client_id") == ["grafana"] and q.get("response_type") == ["code"]
             and q.get("redirect_uri") == [g.url + "/login/generic_oauth"],
             "as the client grafana, with the authorization code and Grafana's exact redirect",
             f"client_id {q.get('client_id')}, response_type {q.get('response_type')}, "
             f"redirect_uri {q.get('redirect_uri')}")
    g.result(q.get("code_challenge_method") == ["S256"] and q.get("code_challenge") and q.get("state"),
             "with PKCE (S256) and a state", f"code_challenge_method {q.get('code_challenge_method')}")

    for path in [f"/api/dashboards/uid/{DASHBOARDS[0]}", "/api/datasources", "/api/search"]:
        status, _, _ = g.request(path)
        g.result(status == 401, f"anonymous {path} -> 401", f"status {status}")
    # The image's default administrator, and with GRAFANA_ADMIN_PASSWORD the module's own one with
    # its real password: neither basic auth nor the login endpoint gives a session.
    tries = [("the image's default administrator", "admin", "admin")]
    if os.environ.get("GRAFANA_ADMIN_PASSWORD"):
        tries.append(("the local administrator, with its real password", "local-admin",
                      os.environ["GRAFANA_ADMIN_PASSWORD"]))
    for who, user, password in tries:
        basic = base64.b64encode(f"{user}:{password}".encode()).decode()
        status, _, _ = g.request("/api/search", headers={"Authorization": f"Basic {basic}"})
        g.result(status == 401, f"{who}, over basic auth -> 401", f"status {status}")
        # Without the login form Grafana has no password sign-in to answer with: 400, or 401.
        status, head, _ = g.request("/login", "POST", {"user": user, "password": password})
        g.result(status in (400, 401) and "grafana_session" not in header(head, "Set-Cookie"),
                 f"{who}, at the login endpoint -> refused, no session", f"status {status}")
    return True


def signed_in(g):
    status, _, body = g.request("/api/user", session=True)
    user = as_json(body) or {}
    g.result(status == 200 and user.get("login"), "the operator's session is valid",
             f"status {status}; sign in again and copy a fresh grafana_session")
    if status != 200:
        return
    for uid in DATASOURCES:
        status, _, body = g.request(f"/api/datasources/uid/{uid}/health", session=True)
        answer = as_json(body) or {}
        g.result(status == 200 and answer.get("status") == "OK", f"data source {uid} answers through Grafana",
                 f"status {status}, {answer.get('message', '')[:200]}")
    # Through a data source a user reaches any path on its port: the log store's must be its
    # read-only query port. Its own port would show this page (read-only) and also stop the store.
    # The read API answers (so a 403 below is the store's, not Grafana's), its own routes do not.
    reads, _, _ = g.request("/api/datasources/proxy/uid/logs/loki/api/v1/status/buildinfo", session=True)
    status, _, _ = g.request("/api/datasources/proxy/uid/logs/config", session=True)
    g.result(reads == 200 and status == 403,
             "the log store's own routes are refused through Grafana (its query port)",
             f"read API {reads}, /config {status}")
    for uid in DASHBOARDS:
        status, _, body = g.request(f"/api/dashboards/uid/{uid}", session=True)
        answer = as_json(body) or {}
        meta = answer.get("meta", {})
        # Grafana marks a dashboard provisioned only while its provider refuses saves from the
        # browser (`canSave` is the user's permission, not the dashboard's).
        g.result(status == 200 and meta.get("provisioned") is True,
                 f"dashboard {uid} loads, provisioned, so the browser cannot save it",
                 f"status {status}, provisioned {meta.get('provisioned')}")
        panels = answer.get("dashboard", {}).get("panels", [])
        broken = [p.get("title") for p in panels if p.get("type") != "row"
                  and any(t.get("datasource", {}).get("uid") not in DATASOURCES for t in p.get("targets", []))]
        g.result(status == 200 and panels and not broken, f"dashboard {uid}: every panel queries a provisioned data source",
                 f"panels {len(panels)}, other data sources in {broken}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--domain", help="the platform's domain (default: the settings)")
    ap.add_argument("--signed-out-only", action="store_true",
                    help="check only what needs no session (without GRAFANA_SESSION)")
    args = ap.parse_args(argv)
    session = os.environ.get("GRAFANA_SESSION", "")
    if not session and not args.signed_out_only:
        print("set GRAFANA_SESSION to a signed-in operator's grafana_session cookie, "
              "or pass --signed-out-only", file=sys.stderr)
        return 2
    g = Grafana(domain_from(args), os.environ.get("CA_FILE"), session)
    if not signed_out(g):
        print("NOT RUN the other checks (Grafana is not reachable)")
    elif session:
        signed_in(g)
    else:
        print("NOT RUN the data sources and dashboards (no GRAFANA_SESSION)")
    print(f"\n{sum(g.results)}/{len(g.results)} passed")
    return 0 if g.results and all(g.results) else 1


if __name__ == "__main__":
    sys.exit(main())
