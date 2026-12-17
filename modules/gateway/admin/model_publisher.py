"""Publish one Keycloak realm's public signing keys outside the chat request path."""
from contextlib import closing
from http.client import HTTPSConnection
from pathlib import Path
import re
import ssl
import sys
import tempfile
import time
from urllib.parse import urlsplit

from .model_keys import MAX_BYTES, REFRESH_SECONDS
from .model_route import decode, encode


TIMEOUT = 5
NAME = "keys.json"
PUBLIC = {"kty", "alg", "use", "kid", "n", "e"}
OPTIONAL = {"x5c", "x5t", "x5t#S256", "key_ops"}


def endpoint(issuer):
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?/realms/[a-zA-Z0-9][a-zA-Z0-9_.-]*", issuer):
        raise ValueError("expected an HTTPS realm issuer")
    url = urlsplit(issuer)
    if url.port == 0 or any(not part or part.startswith("-") or part.endswith("-")
                            for part in url.hostname.split(".")):
        raise ValueError("expected a valid issuer host and port")
    return url.hostname, url.port, url.path + "/protocol/openid-connect/certs"


def fetch(target, ca_file):
    host, port, path = target
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.hostname_checks_common_name = False
    context.load_verify_locations(cafile=ca_file)
    with closing(HTTPSConnection(host, port, timeout=TIMEOUT, context=context)) as client:
        client.request("GET", path, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
        with client.getresponse() as response:
            if (response.status != 200 or response.getheader("Content-Encoding")
                    or response.headers.get_content_type() not in ("application/json", "application/jwk-set+json")):
                raise ValueError("expected a public key set")
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES or response.length:
                raise ValueError("unexpected public key set length")
            return decode(raw)


def selected(document, validate):
    entries = document.get("keys")
    if not isinstance(entries, list):
        raise ValueError("expected an array of public keys")
    keys = []
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("expected a public key")
        if (item.get("alg") != "RS256"
                and (item.get("use") == "enc" or item.get("kty") in ("EC", "OKP"))):
            continue
        if (not PUBLIC <= item.keys() <= PUBLIC | OPTIONAL
                or item.get("key_ops", ["verify"]) != ["verify"]):
            raise ValueError("unexpected signing key fields")
        if (item["kty"] != "RSA" or item["use"] != "sig"
                or any(not isinstance(item[field], str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", item[field])
                       for field in ("n", "e"))):
            raise ValueError("unexpected signing key")
        if item["alg"] in ("RS384", "RS512", "PS256", "PS384", "PS512"):
            continue
        if item["alg"] != "RS256":
            raise ValueError("unexpected algorithm")
        keys.append({name: item[name] for name in sorted(PUBLIC)})
    if not keys:
        raise ValueError("no signing keys")
    validate(keys)
    return keys


def publish(directory, issuer, keys, timestamp):
    """One writer owns this directory. Readers see either complete snapshot."""
    path = directory / NAME
    if path.is_symlink():
        raise ValueError("expected a regular snapshot")
    if path.exists():
        if not path.is_file() or path.stat().st_size > MAX_BYTES:
            raise ValueError("unexpected previous snapshot")
        previous = decode(path.read_bytes())
        if (set(previous) != {"issuer", "refreshed_at", "keys"} or previous["issuer"] != issuer
                or type(previous["refreshed_at"]) is not int or previous["refreshed_at"] >= timestamp):
            raise ValueError("expected an older snapshot for this issuer")
    data = encode(dict(issuer=issuer, refreshed_at=timestamp, keys=keys))
    if len(data) > MAX_BYTES:
        raise ValueError("snapshot too large")
    fresh = tempfile.NamedTemporaryFile(dir=directory, delete=False)
    temporary = Path(fresh.name)
    try:
        with fresh:
            fresh.write(data)
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def refresh(issuer, ca_file, directory, validate):
    try:
        # Age starts at the fetch, never at the end of a delayed file write.
        started = time.monotonic()
        timestamp = int(time.time())
        document = fetch(endpoint(issuer), ca_file)
        keys = selected(document, validate)
        if time.monotonic() - started > TIMEOUT:
            raise TimeoutError("late response")
        publish(directory, issuer, keys, timestamp)
    except Exception:
        # Never log issuer responses, paths, key material or library diagnostics.
        print("Signing key refresh failed.", file=sys.stderr, flush=True)
        return False
    print("Signing keys published.", flush=True)
    return True


def main():
    args = sys.argv[1:]
    watch = len(args) == 4 and args[-1] == "--watch"
    if len(args) != 3 and not watch:
        print("usage: python -m modules.gateway.admin.model_publisher ISSUER CA_FILE DIRECTORY [--watch]",
              file=sys.stderr)
        return 2
    issuer, ca, folder = args[:3]
    try:
        from .model_verifier import public_keys
        endpoint(issuer)
        ca_file, directory = Path(ca), Path(folder)
        if not directory.is_dir() or not ca_file.is_file():
            raise ValueError("missing input")
    except (ImportError, OSError, ValueError):
        print("Check the verifier dependencies, issuer, CA file and output directory.", file=sys.stderr)
        return 2
    try:
        while True:
            ok = refresh(issuer, ca_file, directory, public_keys)
            if not watch:
                return 0 if ok else 1
            time.sleep(REFRESH_SECONDS)
    except KeyboardInterrupt:
        return 0 if watch else 130


if __name__ == "__main__":
    sys.exit(main())
