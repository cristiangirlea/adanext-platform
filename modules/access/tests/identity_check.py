"""Check the client tool and the directory read against the pinned identity server and this
repository's own realm, in a disposable offline network. Synthetic users only.

  python -m modules.access.tests.identity_check
"""
import json
from pathlib import Path
import secrets
import subprocess
import sys
import time

from modules.access.admin import client
from modules.identity.admin import companies
from modules.identity.tests import restore as fixture
from platformctl import values
from platformctl.common import load_toml


ROOT = Path(__file__).resolve().parents[3]
HOME = "/opt/keycloak"
START = f"""
mkdir -p {HOME}/data/import
while [[ ! -f /tmp/ready ]]; do sleep 0.1; done
exec {HOME}/bin/kc.sh start-dev --import-realm
"""
RULES = """
[[rule]]
server = "inventory"
tool = "lookup"
group = "/north/sales"
effect = "allow"
[[rule]]
server = "inventory"
tool = "lookup"
group = "/north/sales/visitors"
effect = "deny"
"""
# Administrator calls for the test's own setup. Each real kcadm.sh call starts a Java process, so only
# one run of the client tool goes through it.
CALL = """
import http.client, json, sys, urllib.parse
asked = json.load(sys.stdin)
link = http.client.HTTPConnection("127.0.0.1", 8080, timeout=30)
form = urllib.parse.urlencode({"grant_type": "password", "client_id": "admin-cli", "username": "admin",
                               "password": asked["password"]})
link.request("POST", "/realms/master/protocol/openid-connect/token", form,
             {"Content-Type": "application/x-www-form-urlencoded"})
token = json.loads(link.getresponse().read())["access_token"]
link.request(asked["method"], "/admin/realms/mcp/" + asked["path"], json.dumps(asked["body"]) if asked["body"] else None,
             {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
reply = link.getresponse()
print(json.dumps([reply.status, reply.read().decode()]))
"""
# The service as it ships, on a shorter timer. It runs for the whole check and is never restarted.
SERVE = """
import sys
sys.path.insert(0, "/fixture")
import access
log = open("/tmp/log", "w", buffering=1)
realm = access.Realm("http://127.0.0.1:8080", "mcp", "access-directory", "/tmp/secret", timeout=3)
directory = access.Directory(realm, "/tmp/rules", lambda **event: print(access.json.dumps(event), file=log),
                             every=1, max_age=8)
access.threading.Thread(target=directory.run, daemon=True).start()
access.os.mkdir("/tmp/audit")
records = access.trail.Trail("/tmp/audit", 30, print)
access.Server(("127.0.0.1", 18090), directory, records).serve_forever()
"""
WRITE = """
import json, os, sys
os.makedirs("/tmp/rules", exist_ok=True)
for name, text in json.load(sys.stdin).items():
    with open("/tmp/new", "w") as f:
        f.write(text)
    os.replace("/tmp/new", "/tmp/" + name)
"""
# Asks until the callers with the tool are exactly those expected, or the time is up.
ASK = """
import http.client, json, sys, time
asked = json.load(sys.stdin)
began = time.monotonic()
while True:
    seen = {}
    for name, (subject, company) in asked["callers"].items():
        question = {"server": "inventory", "company": company, "subject": subject, "method": "tools/call", "tool": "lookup"}
        try:
            link = http.client.HTTPConnection("127.0.0.1", 18090, timeout=5)
            link.request("POST", "/v1/decision", json.dumps(question))
            reply = link.getresponse()
            body = reply.read()
            seen[name] = json.loads(body)["tools"] if reply.status == 200 else reply.status
            link.close()
        except OSError:
            seen[name] = "no answer"
    took = time.monotonic() - began
    if seen == asked["expected"] or took > asked["within"]:
        break
    time.sleep(0.2)
print(json.dumps({"seen": seen, "seconds": took, "log": open("/tmp/log").read().splitlines()}))
"""


def check(condition, name):
    if not condition:
        raise fixture.Failed(name)


def main():
    try:
        with fixture.local_engine():
            count = run()
    except (fixture.Failed, companies.Failed) as error:
        print("access:", error if isinstance(error, fixture.Failed) else "the client tool failed", file=sys.stderr)
        return 1
    print(f"access: {count} identity checks passed")
    return 0


def run():
    example = load_toml(str(ROOT / "config" / "platform.example.toml"))
    realm = values.substitute((ROOT / "modules/identity/base/realm.json").read_text(encoding="utf-8"), example)
    admin, secret = secrets.token_hex(16), secrets.token_hex(32)
    program = ROOT / "modules/access/base/access.py"
    environment = {"KC_BOOTSTRAP_ADMIN_USERNAME": "admin", "KC_BOOTSTRAP_ADMIN_PASSWORD": admin,
                   "KC_HOSTNAME": "https://auth.example.invalid", "KC_HTTP_ENABLED": "true",
                   "KC_HTTP_HOST": "127.0.0.1", "KC_CACHE": "local", "MCP_SMOKE_SECRET": secrets.token_hex(16)}
    with fixture.container(
            "none", "--memory", "1536m", "--user", "1000:0",
            "--tmpfs", f"{HOME}/data:rw,noexec,nosuid,nodev,size=128m,uid=1000,mode=0700",
            *[a for k, v in environment.items() for a in ("--env", f"{k}={v}")],
            "--entrypoint", "/bin/bash", fixture.IDENTITY, "-ec", START) as server, \
         fixture.container(
            "container:" + server, "--read-only", "--memory", "256m", "--user", "65532:65532",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=8m",
            "--mount", f"type=bind,src={program},dst=/fixture/access.py,readonly",
            "--mount", f"type=bind,src={program.with_name('trail.py')},dst=/fixture/trail.py,readonly",
            fixture.PYTHON, "sleep", "300") as reader:
        fixture.docker("start", server)
        fixture.docker("exec", "-i", server, "sh", "-ec",
                       f"until [ -d {HOME}/data/import ]; do sleep 0.1; done;"
                       f"cat > {HOME}/data/import/mcp-realm.json; touch /tmp/ready", data=realm.encode())

        def kcadm(args, body=None):
            command = ["docker", "--host", fixture._endpoint.get(), "exec", "-i",
                       # Each call starts a Java process of its own, so start it cheaply.
                       "--env", "KC_OPTS=-XX:TieredStopAtLevel=1 -XX:+UseSerialGC", server, companies.KCADM, *args]
            command += ["--config", "/tmp/kcadm.config"] + ([] if args[0] == "config" else ["-r", companies.REALM])
            try:
                result = subprocess.run(command, input=json.dumps(body).encode() if body is not None else b"",
                                        capture_output=True, timeout=60)
            except subprocess.TimeoutExpired:
                # Its text would show the command, and with it the password.
                raise companies.Failed("kcadm.sh: no answer") from None
            if result.returncode:
                text = (result.stderr or result.stdout).decode("utf-8", "replace")
                raise (companies.NotFound if "Resource not found" in text else companies.Failed)(text.strip())
            return result.stdout.decode("utf-8")

        end = time.monotonic() + 90
        while True:
            try:
                kcadm(["config", "credentials", "--server", "http://127.0.0.1:8080", "--realm", "master",
                       "--user", "admin", "--password", admin])
                break
            except companies.Failed:
                check(time.monotonic() < end, "the identity server did not start")
                time.sleep(1)
        fixture.docker("start", reader)

        def direct(args, body=None):
            verb, path, *rest = args
            query = "&".join(v for k, v in zip(rest, rest[1:]) if k == "-q")
            method = {"get": "GET", "create": "POST", "update": "PUT", "delete": "DELETE"}[verb]
            asked = {"method": method, "path": path + ("?" + query if query else ""), "body": body, "password": admin}
            status, text = json.loads(fixture.docker("exec", "-i", reader, "python", "-IB", "-c", CALL,
                                                      data=json.dumps(asked).encode()))
            if not 200 <= status < 300:
                raise (companies.NotFound if status == 404 else companies.Failed)(f"{verb} {path}: {status} {text[:300]}")
            return text

        return checks(kcadm, direct, server, reader, secret)


def checks(kcadm, direct, server, reader, secret):
    done = 0

    def passed(condition, name):
        nonlocal done
        check(condition, name)
        done += 1

    companies.prepare(direct, lambda text: None)
    said = []
    client.apply(kcadm, said.append, secret)
    passed(client.problems(direct, secret) == [], "the client is not as wanted after apply")
    said.clear()
    client.apply(direct, said.append, secret)
    passed(said == [f"client {client.CLIENT}: as wanted"], "a second apply changed something")

    def created(path, body):
        direct(["create", path, "-f", "-"], body)

    def find(path, key, value):
        return next(r["id"] for r in json.loads(direct(["get", path, "-q", "max=100"])) if r[key] == value)

    groups = {}
    for path in ("/north", "/north/sales", "/north/sales/emea", "/north/sales/visitors", "/south", "/south/sales"):
        parent, name = path.rsplit("/", 1)
        where = f"groups/{groups[parent]}/children" if parent else "groups"
        created(where, {"name": name})
        groups[path] = find(where, "name", name)
    users = {}
    for name, tenant, joined, enabled in (
            ("member", "north", ["/north/sales/emea"], True), ("direct", "north", ["/north/sales"], True),
            ("visitor", "north", ["/north/sales/emea", "/north/sales/visitors"], True),
            ("parent", "north", ["/north"], True), ("south", "south", ["/south/sales"], True),
            ("disabled", "north", ["/north/sales"], False), ("mixed", "north", ["/north/sales", "/south"], True),
            ("nobody", None, ["/north/sales"], True)):
        created("users", {"username": name, "enabled": enabled, "groups": joined,
                          "attributes": {"company": [tenant]} if tenant else {}})
        users[name] = [find("users", "username", name), tenant or "north"]

    def python(program, value, timeout=30):
        return fixture.docker("exec", "-i", reader, "python", "-IB", "-c", program, data=json.dumps(value).encode(),
                              timeout=timeout)

    def wait(name, *granted, within=6, refused=None):
        expected = {n: refused or (["lookup"] if n in granted else []) for n in users}
        reply = json.loads(python(ASK, {"callers": users, "expected": expected, "within": within}, within + 15))
        passed(reply["seen"] == expected, f"{name}: {reply['seen']}")
        return reply

    python(WRITE, {"secret": secret, "rules/rules.toml": RULES, "rules/suspended.toml": "companies = []\n"})
    fixture.docker("exec", "-d", reader, "python", "-IB", "-c", SERVE)
    log = wait("the first read", "member", "direct", within=20)["log"]
    passed(json.loads(log[-1]) == {"event": "directory", "state": "current", "members": 5}, "the first read's count")
    python(WRITE, {"rules/suspended.toml": 'companies = ["north"]\n'})
    wait("a suspended company")
    python(WRITE, {"rules/suspended.toml": "companies = []\n"})
    wait("a restored company", "member", "direct")
    direct(["delete", f"users/{users['member'][0]}/groups/{groups['/north/sales/emea']}"])
    wait("a removed member", "direct")
    direct(["update", f"users/{users['direct'][0]}", "-f", "-"], {"enabled": False})
    wait("a disabled account")
    direct(["update", f"users/{users['direct'][0]}", "-f", "-"], {"enabled": True})
    wait("a restored account", "direct")
    python(WRITE, {"rules/rules.toml": "rule = []\n"})
    wait("a removed rule")
    python(WRITE, {"rules/rules.toml": RULES})
    wait("a restored rule", "direct")
    python(WRITE, {"secret": "0" * 64})
    log = wait("a wrong secret", refused=503, within=12)["log"]
    passed(json.loads(log[-1])["reason"] == "identity: answered 401", "a wrong secret's reason")
    python(WRITE, {"secret": secret})
    wait("the right secret again", "direct")
    cid, manager = client.one(direct, client.CLIENT)["id"], client.one(direct, client.MANAGER)["id"]
    extra = [{"id": r["id"], "name": r["name"]} for r in json.loads(direct(["get", f"clients/{manager}/roles"]))
             if r["name"] == "manage-users"]
    direct(["create", f"users/{client.rights(direct, cid)[0]}/role-mappings/clients/{manager}", "-f", "-"], extra)
    passed(client.problems(direct, secret) == ["its service account must hold view-users and nothing else"],
           "an added right went unnoticed")
    # Last: the identity server is gone for good. Access goes on until the limit, then ends.
    wait("before the outage", "direct")
    fixture.docker("stop", "--time", "0", server)
    seconds = wait("a stopped identity server", refused=503, within=20)["seconds"]
    passed(4 < seconds < 11, f"access ended after {seconds} seconds, not at the limit")
    return done


if __name__ == "__main__":
    sys.exit(main())
