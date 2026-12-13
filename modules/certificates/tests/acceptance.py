"""The certificates module's acceptance check, against a running cluster, read-only (kubectl get and
one TLS connection per host; it changes nothing and reads no Secret):

- the ClusterIssuers platform and platform-internal are ready;
- every Certificate issued by either is ready and stays valid for at least a week (cert-manager
  renews it well before that);
- every host a Certificate from platform names, and every host given with --expect, has an
  Ingress TLS entry, and every TLS entry for it names the Secret of a Certificate from platform in
  its namespace that covers it (an entry without one would be served the ingress controller's
  default certificate); there is at least one such host. Ingresses for other hosts are not
  checked;
- each of those hosts serves a certificate that the given CA file alone verifies, for that host.

The CA file is the CA certificate a workstation trusts, exported by an administrator (README).

Usage: python modules/certificates/tests/acceptance.py --ca-file platform-ca.crt [--context NAME]
       [--address IP] [--expect HOST ...]
--expect names a host that must be served even if no Certificate names it (a module whose
Certificate is missing would otherwise go unnoticed).
--address connects to that IP for every host (with the host name still sent and checked), for a
workstation whose DNS does not resolve the platform's names.
Exit 0 when every check passes, 1 otherwise.
"""
import argparse
import datetime
import json
import socket
import ssl
import subprocess
import sys

ISSUER = "platform"
# The issuer for cluster service names (decision 0020): its certificates are checked for readiness
# only, since no Ingress serves them.
INTERNAL = "platform-internal"
MIN_VALID = datetime.timedelta(days=7)


class Failed(Exception):
    pass


def kubectl(context):
    def run(args):
        cmd = ["kubectl"] + (["--context", context] if context else []) + args
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failed(f"kubectl {' '.join(args)}: {e}")
        if r.returncode != 0:
            raise Failed(f"kubectl {' '.join(args)}: {r.stderr.strip()}")
        return r.stdout
    return run


def ready(obj):
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in obj.get("status", {}).get("conditions", []))


def from_platform(cert, issuer=ISSUER):
    ref = cert.get("spec", {}).get("issuerRef", {})
    return (ref.get("name") == issuer and ref.get("kind") == "ClusterIssuer"
            and ref.get("group", "cert-manager.io") == "cert-manager.io")


def served(host, cadata, address=None, port=443, timeout=10):
    """The expiry of the certificate host serves, verified against cadata only; raises Failed."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # verifies the chain and the host name
    try:
        context.load_verify_locations(cadata=cadata)
    except ssl.SSLError as e:
        raise Failed(f"the platform CA does not load: {e}")
    try:
        with socket.create_connection((address or host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                not_after = tls.getpeercert()["notAfter"]
    except (OSError, ssl.SSLError, KeyError) as e:
        raise Failed(str(e))
    return datetime.datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), datetime.timezone.utc)


def check(run, connect, now=None, expect=()):
    """Each check as (name, passed, detail). `run(args)` returns kubectl's output or raises Failed;
    `connect(host)` returns the served certificate's expiry once the CA verifies it, or raises Failed."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    results = []
    for name in (ISSUER, INTERNAL):
        issuer = json.loads(run(["get", "clusterissuers.cert-manager.io", name, "-o", "json"]))
        results.append((f"issuer {name} ready", ready(issuer), "Ready" if ready(issuer) else "not Ready"))

    items = json.loads(run(["get", "certificates.cert-manager.io", "-A", "-o", "json"])).get("items", [])
    certs = [c for c in items if from_platform(c)]
    for c in certs + [c for c in items if from_platform(c, INTERNAL)]:
        name = f"{c['metadata'].get('namespace')}/{c['metadata']['name']}"
        not_after = c.get("status", {}).get("notAfter")
        try:
            left = datetime.datetime.fromisoformat(not_after) - now if not_after else None
        except ValueError:
            left = None
        valid = left is not None and left >= MIN_VALID
        results.append((f"{name} ready", ready(c) and valid,
                        f"{'Ready' if ready(c) else 'not Ready'}, valid until {not_after or 'unknown'}"))
    by_secret = {(c["metadata"].get("namespace"), c.get("spec", {}).get("secretName")): c for c in certs}

    expected = {h: None for h in expect}
    for c in certs:
        for h in c.get("spec", {}).get("dnsNames", []):
            expected.setdefault(h, None)
    entries = {h: [] for h in expected}
    ingresses = json.loads(run(["get", "ingresses.networking.k8s.io", "-A", "-o", "json"])).get("items", [])
    for ing in ingresses:
        ns, name = ing["metadata"].get("namespace"), ing["metadata"]["name"]
        for entry in ing.get("spec", {}).get("tls") or []:
            for h in entry.get("hosts") or []:
                if h in entries:
                    entries[h].append((ns, name, entry.get("secretName")))
    hosts = {}
    for h, found in entries.items():
        problems = []
        for ns, name, secret in found:
            cert = by_secret.get((ns, secret))
            if cert is None:
                problems.append(f"ingress {ns}/{name} serves Secret {secret or '(none)'}, which no Certificate "
                                f"from {ISSUER} in {ns} writes")
            elif h not in cert.get("spec", {}).get("dnsNames", []):
                problems.append(f"ingress {ns}/{name}: Certificate {cert['metadata']['name']} does not cover it")
        if not found:
            problems.append("no Ingress serves it with TLS")
        results.append((f"{h} ingress", not problems,
                        "; ".join(problems) or ", ".join(f"{ns}/{name} with Secret {secret}" for ns, name, secret in found)))
        if not problems:
            hosts[h] = None
    results.append(("hosts to check", bool(expected), f"{len(expected)} expected"))
    for host in hosts:
        try:
            expiry = connect(host)
        except Failed as e:
            results.append((f"{host} served", False, f"not verified by the platform CA: {e}"))
            continue
        results.append((f"{host} served", expiry - now >= MIN_VALID,
                        f"verified by the platform CA, valid until {expiry:%Y-%m-%d}"))
    return results


def read_ca(path):
    try:
        with open(path, encoding="ascii") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise Failed(f"{path}: {e}")
    if "-----BEGIN CERTIFICATE-----" not in text:
        raise Failed(f"{path}: not a PEM certificate")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--ca-file", required=True, help="the platform CA certificate (PEM) a workstation trusts")
    parser.add_argument("--context", help="kubectl context (default: the current one)")
    parser.add_argument("--address", help="connect to this IP for every host (default: resolve the host)")
    parser.add_argument("--expect", action="append", default=[], metavar="HOST",
                        help="a host that must be served (repeatable)")
    args = parser.parse_args(argv)
    try:
        cadata = read_ca(args.ca_file)
        results = check(kubectl(args.context), lambda host: served(host, cadata, args.address),
                        expect=args.expect)
    except (Failed, ValueError, KeyError) as e:
        print(f"FAIL {e}")
        return 1
    for name, passed, detail in results:
        print(f"{'ok  ' if passed else 'FAIL'} {name}: {detail}")
    return 0 if results and all(passed for _, passed, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
