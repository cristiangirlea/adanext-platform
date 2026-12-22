"""Answer the gateway: which tools may this caller use on this MCP server, right now?

A background loop keeps a snapshot of the realm's users and groups and of the operator's rules.
Each question is answered from memory. Whenever the snapshot cannot be trusted the answer is a
refusal, never an older or a wider grant. Standard library only: it runs as a mounted file."""
from collections import namedtuple
from contextlib import closing, suppress
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import threading
import time
import tomllib
from urllib.parse import quote, urlencode, urlsplit

# Isolated mode leaves the program's own folder out of the search path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trail  # noqa: E402


COMPANY = re.compile(r"[a-z]([a-z0-9-]{0,38}[a-z0-9])?")
TARGET = re.compile(r"[a-zA-Z0-9._-]+")
QUESTION = {"server", "company", "subject", "method", "tool"}
MAX_QUESTION = 16 * 1024
# So a caller cannot fill the audit trail with long names.
MAX_NAME = 256
MAX_REPLY = 32 * 1024 * 1024
MAX_USERS = 20_000
MAX_GROUPS = 5_000
# Changed users read one by one in one round; the rest have no tools until a later round.
MAX_CHANGED = 500
EVERY = 20
# From the start of the last complete read, so a slow read shortens its own validity.
MAX_AGE = 90
# The folder on the audit volume where the copy jobs keep their state.
COPIED = "copied"


class Refused(Exception):
    """No trustworthy answer. The message is for the operator's log and names no user."""


Member = namedtuple("Member", "company groups")
Snapshot = namedtuple("Snapshot", "members rules suspended started")


def printable(value):
    return isinstance(value, str) and value.isprintable() and value != "" and value.strip() == value


def company(value):
    return isinstance(value, str) and value != "unknown" and COMPANY.fullmatch(value) is not None


def group_path(value):
    """A full group path as its segments, or None when no rule could name it."""
    if not printable(value):
        return None
    first, *parts = value.split("/")
    if first or not parts or not company(parts[0]):
        return None
    if any(not printable(p) or p in (".", "..") for p in parts[1:]):
        return None
    return tuple(parts)


def member_path(value):
    """A group of the realm as far as a rule can name it, so a deny above an oddly named group still
    counts. None for a group of no company. Anything but a path means the answer is incomplete."""
    if not isinstance(value, str) or not value.startswith("/") or value == "/":
        raise Refused("identity: a group without its path")
    parts = value.split("/")[1:]
    if not company(parts[0]):
        return None
    end = 1
    while end < len(parts) and group_path("/" + "/".join(parts[:end + 1])):
        end += 1
    return tuple(parts[:end])


def table(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError, RecursionError):
        raise Refused(f"{Path(path).name}: missing or not valid TOML") from None


def read_rules(path):
    """{(company, server): {tool: [(group, allow)]}} from the format `platformctl permissions` reads."""
    data = table(path)
    if set(data) != {"rule"} or not isinstance(data["rule"], list):
        raise Refused("rules.toml: expected only [[rule]] entries, or rule = []")
    rules = {}
    for number, rule in enumerate(data["rule"], 1):
        where = f"rules.toml: rule {number}"
        if not isinstance(rule, dict) or set(rule) != {"server", "tool", "group", "effect"}:
            raise Refused(f"{where}: expected server, tool, group and effect")
        group = group_path(rule["group"])
        if group is None:
            raise Refused(f"{where}: expected a full group path starting with /company")
        if not all(isinstance(rule[k], str) and TARGET.fullmatch(rule[k]) for k in ("server", "tool")):
            raise Refused(f"{where}: use letters, digits, dot, underscore or hyphen in server and tool")
        if rule["effect"] not in ("allow", "deny"):
            raise Refused(f"{where}: effect must be allow or deny")
        tools = rules.setdefault((group[0], rule["server"]), {})
        tools.setdefault(rule["tool"], []).append((group, rule["effect"] == "allow"))
    return rules


def read_suspended(path):
    data = table(path)
    if set(data) != {"companies"} or not isinstance(data["companies"], list) \
            or not all(company(c) for c in data["companies"]):
        raise Refused("suspended.toml: expected only companies, a list of company names")
    return frozenset(data["companies"])


def read_config(folder):
    """The rules and suspended companies of one version of the mounted ConfigMap. The kubelet swaps
    versions by pointing `..data` at a new folder, and mixing two could grant what neither does."""
    link = Path(folder) / "..data"
    for _ in range(3):
        version = os.path.realpath(link if link.exists() else folder)
        try:
            return read_rules(Path(version) / "rules.toml"), read_suspended(Path(version) / "suspended.toml")
        except Refused:
            # The old version is deleted after a swap, so a missing file may only mean a newer one.
            if os.path.realpath(link if link.exists() else folder) == version:
                raise
    raise Refused("rules: changing too fast to read")


def allowed(snapshot, server, tenant, subject):
    """The exact tools, sorted. An allow or deny covers everything below its group and a deny wins."""
    member = snapshot.members.get(subject)
    if member is None or member.company != tenant or tenant in snapshot.suspended:
        return []
    above = {g[:n] for g in member.groups for n in range(1, len(g) + 1)}
    return sorted(tool for tool, grants in snapshot.rules.get((tenant, server), {}).items()
                  if {allow for group, allow in grants if group in above} == {True})


class Realm:
    """Read-only client of the identity module's admin API, over one kept-alive connection."""

    def __init__(self, url, realm, client, secret_file, timeout=30):
        parts = urlsplit(url)
        if parts.scheme != "http" or not parts.hostname or parts.path not in ("", "/"):
            raise ValueError("expected an http address inside the cluster, without a path")
        self.host, self.port = parts.hostname, parts.port or 80
        self.realm, self.client, self.secret_file, self.timeout = quote(realm, safe=""), client, secret_file, timeout

    def send(self, connection, method, path, body=None, headers=None):
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            raw = response.read(MAX_REPLY + 1)
        except (OSError, HTTPException):
            raise Refused("identity: no answer") from None
        if response.status != 200:
            raise Refused(f"identity: answered {response.status}")
        if len(raw) > MAX_REPLY:
            raise Refused("identity: answer too large")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise Refused("identity: answer is not JSON") from None

    def token(self, connection):
        try:
            secret = Path(self.secret_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise Refused("client secret: cannot be read") from None
        body = urlencode({"grant_type": "client_credentials", "client_id": self.client, "client_secret": secret})
        reply = self.send(connection, "POST", f"/realms/{self.realm}/protocol/openid-connect/token", body,
                          {"Content-Type": "application/x-www-form-urlencoded"})
        token = reply.get("access_token") if isinstance(reply, dict) else None
        if not isinstance(token, str) or not token:
            raise Refused("identity: answered without a token")
        return token

    def members(self, last=None):
        """{user id: Member} for every enabled user of exactly one company.

        The groups are read one after the other, so a user who moves between two of them can be
        missing from both. Whoever differs from the `last` read is therefore read again alone, in one
        query that cannot miss a group."""
        with closing(HTTPConnection(self.host, self.port, timeout=self.timeout)) as connection:
            headers = {"Authorization": "Bearer " + self.token(connection)}

            def rows(path, limit, what, **query):
                # One query for the whole list: paging could miss a member of a denied group when
                # the list changes between pages.
                page = self.send(connection, "GET", f"/admin/realms/{self.realm}/{path}?"
                                 + urlencode(dict(query, first=0, max=limit + 1)), headers=headers)
                if not isinstance(page, list) or not all(
                        isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] for r in page):
                    raise Refused(f"identity: unexpected list of {what}")
                if len(page) > limit:
                    raise Refused(f"identity: more than {limit} {what}")
                return {r["id"]: r for r in page}

            users = rows("users", MAX_USERS, "users", briefRepresentation="false", enabled="true")
            tenants, joined = {}, {}
            for uid, user in users.items():
                attributes = user.get("attributes")
                names = attributes.get("company") if isinstance(attributes, dict) else None
                if user.get("enabled") is True and isinstance(names, list) and len(names) == 1 and company(names[0]):
                    tenants[uid], joined[uid] = names[0], set()
            groups = {}
            level = ["groups"]
            while level:
                deeper = []
                for path in level:
                    found = rows(path, MAX_GROUPS, "groups", briefRepresentation="true")
                    groups.update(found)
                    if len(groups) > MAX_GROUPS:
                        raise Refused(f"identity: more than {MAX_GROUPS} groups")
                    for gid, group in found.items():
                        if group.get("subGroupCount") != 0:
                            deeper.append(f"groups/{quote(gid, safe='')}/children")
                level = deeper
            foreign = set()
            for gid, group in groups.items():
                path = member_path(group.get("path"))
                if path is None:
                    continue
                for uid in rows(f"groups/{quote(gid, safe='')}/members", MAX_USERS, "members",
                                briefRepresentation="true"):
                    if uid in tenants:
                        joined[uid].add(path)
                        if path[0] != tenants[uid]:
                            foreign.add(uid)
            # Membership across companies is a mistake that must grant nothing on either side.
            found = {uid: Member(tenants[uid], frozenset(joined[uid])) for uid in tenants if uid not in foreign}
            if last is None:
                return found
            changed = [uid for uid, member in found.items() if last.get(uid) != member]
            for number, uid in enumerate(changed):
                member = found.pop(uid)
                if number < MAX_CHANGED:
                    paths = {member_path(g.get("path")) for g in rows(
                        f"users/{quote(uid, safe='')}/groups", MAX_GROUPS, "groups", briefRepresentation="true").values()}
                    paths.discard(None)
                    if all(path[0] == member.company for path in paths):
                        found[uid] = Member(member.company, frozenset(paths))
            return found


class Directory:
    def __init__(self, realm, folder, say, *, every=EVERY, max_age=MAX_AGE, clock=time.monotonic):
        self.realm, self.folder, self.say = realm, Path(folder), say
        self.every, self.max_age, self.clock = every, max_age, clock
        self.snapshot, self.last, self.trouble = None, None, "starting"
        self.stop = threading.Event()

    def refresh(self):
        """Replace the whole snapshot or none of it."""
        try:
            rules, suspended = read_config(self.folder)
        except Refused as problem:
            # An unreadable deny must not leave the older grants in force.
            self.snapshot = None
            return self.report(str(problem))
        try:
            if self.last is None:
                self.last = self.realm.members()
            started = self.clock()
            members = self.realm.members(self.last)
        except Refused as problem:
            # Rules and suspensions still apply to the last membership until it is too old.
            if self.snapshot is not None:
                self.snapshot = self.snapshot._replace(rules=rules, suspended=suspended)
            return self.report(str(problem))
        self.snapshot = Snapshot(members, rules, suspended, started)
        self.last = members
        self.report(None, len(members))

    def report(self, problem, members=None):
        if problem != self.trouble:
            self.trouble = problem
            if problem:
                self.say(event="directory", state="failing", reason=problem)
            else:
                self.say(event="directory", state="current", members=members)

    def current(self):
        snapshot = self.snapshot
        if snapshot is None or self.clock() - snapshot.started > self.max_age:
            raise Refused("directory: no current snapshot")
        return snapshot

    def run(self):
        while not self.stop.is_set():
            began = self.clock()
            try:
                self.refresh()
            except Exception as error:
                # An unforeseen reply must age the snapshot out, not end the loop.
                self.report(f"unexpected {type(error).__name__}")
            self.stop.wait(max(1, self.every - (self.clock() - began)))


def question(raw):
    try:
        asked = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("expected JSON") from None
    if not isinstance(asked, dict) or set(asked) != QUESTION or not all(isinstance(v, str) for v in asked.values()):
        raise ValueError("expected five text fields")
    if not TARGET.fullmatch(asked["server"]):
        raise ValueError("expected a server name")
    if asked["method"] == "tools/call" and not asked["tool"]:
        raise ValueError("expected the tool's name")
    if len(asked["tool"]) > MAX_NAME or len(asked["subject"]) > MAX_NAME:
        raise ValueError("name too long")
    return asked


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # The gateway keeps connections open between questions.
    timeout = 75

    def log_message(self, *args):
        pass

    def reply(self, status, body=b""):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/livez":
            return self.reply(200)
        if self.path == "/readyz":
            try:
                self.server.directory.current()
            except Refused:
                return self.reply(503)
            return self.reply(200 if self.server.trail.healthy() else 503)
        self.reply(404)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,6}", lengths[0]) or int(lengths[0]) > MAX_QUESTION
                or "Transfer-Encoding" in self.headers):
            self.close_connection = True
            return self.reply(400)
        raw = self.rfile.read(int(lengths[0]))
        if self.path != "/v1/decision":
            return self.reply(404)
        # A refusal carries no body: the gateway passes an error's body on to the caller.
        try:
            asked = question(raw)
        except ValueError:
            return self.reply(400)
        try:
            tools = allowed(self.server.directory.current(), asked["server"], asked["company"], asked["subject"])
        except Refused:
            tools = None
        if asked["method"] == "tools/call":
            try:
                self.server.trail.write(decision="allowed" if asked["tool"] in (tools or []) else "refused",
                                        **{k: asked[k] for k in ("company", "subject", "server", "tool")})
            except trail.Unwritten:
                return self.reply(503)
        if tools is None:
            return self.reply(503)
        self.reply(200, json.dumps({"tools": tools}).encode())


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, directory, records, handler=Handler):
        self.directory, self.trail = directory, records
        super().__init__(address, handler)

    def handle_error(self, request, client_address):
        # The kind only: a traceback could carry a caller's details. A closed connection is routine.
        error = sys.exception()
        if not isinstance(error, (ConnectionError, TimeoutError)):
            say(event="request", state="failed", reason=type(error).__name__)


def copies(folder):
    """When the copies outside the cluster last held every record (audit_copy.py writes it), or when they
    were first asked for. None when they never were; 0, long overdue, when that cannot be read."""
    try:
        state = json.loads((folder / COPIED / "state.json").read_bytes())
        return int(state["caught_up"] or state["asked"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return 0


class Metrics(BaseHTTPRequestHandler):
    """The audit volume for the telemetry module, on a port of its own: no user, company or tool."""
    timeout = 10

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/metrics":
            return self.send_error(404)
        try:
            disk = shutil.disk_usage(self.server.trail.folder)
            space = {"access_audit_free_bytes": disk.free, "access_audit_size_bytes": disk.total}
        except OSError:
            # Unknown, not zero: AccessAuditVolumeUnmeasured fires on the missing series.
            space = {}
        values = {"access_audit_healthy": int(self.server.trail.healthy()), **space}
        copied = copies(self.server.trail.folder)
        if copied is not None:
            values["access_audit_copied_seconds"] = copied
        body = "".join(f"# TYPE {name} gauge\n{name} {value}\n" for name, value in values.items()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def say(**event):
    print(json.dumps(event), flush=True)


def main(environment=os.environ):
    try:
        realm = Realm(environment["ACCESS_IDENTITY_URL"], environment["ACCESS_REALM"], environment["ACCESS_CLIENT"],
                      environment["ACCESS_SECRET_FILE"])
        directory = Directory(realm, environment["ACCESS_RULES"], say)
        records = trail.Trail(environment["ACCESS_AUDIT"], int(environment["ACCESS_AUDIT_DAYS"]), say)
        # Where the jobs of audit-copy.yaml keep how far they came. A full volume must not stop the service.
        with suppress(OSError):
            (records.folder / COPIED).mkdir(exist_ok=True)
        address = environment.get("ACCESS_ADDRESS", "0.0.0.0")
        ports = int(environment["ACCESS_PORT"]), int(environment["ACCESS_METRICS_PORT"])
    except (KeyError, ValueError) as error:
        print(f"access: set {error}" if isinstance(error, KeyError) else f"access: {error}", file=sys.stderr)
        return 1
    except (trail.Damaged, OSError) as error:
        # Going on would hide the damage under new records.
        print(f"access: audit trail: {error if isinstance(error, trail.Damaged) else 'cannot be used'}", file=sys.stderr)
        return 1
    servers = []
    for port, handler in zip(ports, (Handler, Metrics)):
        try:
            servers.append(Server((address, port), directory, records, handler))
        except OSError as error:
            print(f"access: cannot listen on port {port}: {error.strerror}", file=sys.stderr)
            for opened in servers:
                opened.server_close()
            records.close()
            return 1
    server, metrics = servers
    threading.Thread(target=directory.run, daemon=True).start()
    threading.Thread(target=metrics.serve_forever, daemon=True).start()

    def finish(*_):
        directory.stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, finish)
    signal.signal(signal.SIGINT, finish)
    with server:
        server.serve_forever()
    records.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
