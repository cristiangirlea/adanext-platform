"""Report a digest of a synthetic realm inside the isolated restore fixture."""
from hashlib import sha256
from http.client import HTTPConnection
import json
import sys
import time


def fetch(path):
    client = HTTPConnection("127.0.0.1", 8080, timeout=4)
    try:
        client.request("GET", path)
        response = client.getresponse()
        data = response.read(262145)
        if len(data) > 262144:
            raise ValueError()
        return response.status, data
    finally:
        client.close()


def discovery(realm):
    return fetch("/realms/" + realm + "/.well-known/openid-configuration")


def witness(realm):
    status, data = discovery(realm)
    if status == 404:
        return "absent"
    if status != 200:
        raise ValueError()
    issuer = "https://identity.example.invalid/realms/" + realm
    doc = json.loads(data)
    certs = "/realms/" + realm + "/protocol/openid-connect/certs"
    if doc["issuer"] != issuer or doc["jwks_uri"] != "https://identity.example.invalid" + certs:
        raise ValueError()
    status, data = fetch(certs)
    if status != 200:
        raise ValueError()
    keys = sorted((k["kid"], k["n"], k["e"]) for k in json.loads(data)["keys"]
                  if k.get("use") == "sig" and k.get("kty") == "RSA")
    if not keys or not all(isinstance(s, str) and s for row in keys for s in row):
        raise ValueError()
    return sha256(json.dumps([issuer, keys]).encode()).hexdigest()


def run(realm):
    end = time.monotonic() + 150
    while time.monotonic() < end:
        try:
            if discovery("master")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise TimeoutError()
    return witness(realm)


if __name__ == "__main__":
    print(run(sys.argv[1]))
