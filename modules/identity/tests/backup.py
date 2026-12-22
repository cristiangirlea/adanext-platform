"""Run the scheduled backup's own script against a synthetic identity database, using only pinned
local images: a good backup, damaged, truncated and incomplete dumps, a full volume, two
runs at once, expiry, and a restore that Keycloak then serves. No installed system or input files."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import re
import shlex
import subprocess
import sys

from modules.identity.tests import restore as drill
from modules.identity.tests.restore import Failed, docker

BASE = Path(__file__).parents[1] / "base"
SCRIPT = (BASE / "backup.sh").read_text(encoding="utf-8")
RESTORE = (Path(__file__).parents[1] / "admin" / "restore.sh").read_text(encoding="utf-8")
REALM = "mcp"
# As the CronJob sets them, except the addresses: the database is on the shared loopback.
ENV = ("BACKUP_DIR=/backups", "BACKUP_WORK=/work", "TMPDIR=/work", "BACKUP_PRIMARY=127.0.0.1",
       "BACKUP_SOURCE=127.0.0.1", "PGDATABASE=keycloak", "PGUSER=keycloak", "PGHOST=127.0.0.1")
# The password arrives on stdin, so it is on no command line.
WITH_PASSWORD = 'IFS= read -r PGPASSWORD; export PGPASSWORD; cd /backups; '
# Stand in front of pg_dump: each runs the real one, then does its harm to the file it wrote.
SHIM = """#!/bin/bash
/usr/bin/pg_dump "$@" || exit
while [ "$#" -gt 0 ]; do [ "$1" != -f ] || file=$2; shift; done
size=$(stat -c %s "$file")
"""
HARM = {
    "damaged": SHIM + 'head -c 4096 /dev/zero | tr "\\0" x | dd of="$file" bs=1 seek=$((size / 2)) conv=notrunc status=none\n',
    "truncated": SHIM + 'truncate -s $((size / 2)) "$file"\n',
    "slow": SHIM + "sleep 6\n",
    # The dump misses what the source has before and after it, or holds another run's row.
    "without": "#!/bin/bash\nq() { psql -Xqw -h 127.0.0.1 -c \"$1\"; }\n"
               "q \"UPDATE user_entity SET realm_id = 'away' WHERE id = 'second'\"\n/usr/bin/pg_dump \"$@\"\n"
               "q \"UPDATE user_entity SET realm_id = (SELECT id FROM realm WHERE name = 'mcp') WHERE id = 'second'\"\n",
    # The same provider with another key in it.
    "rekeyed": "#!/bin/bash\nq() { psql -Xqw -h 127.0.0.1 -c \"$1\"; }\n"
               "q \"UPDATE component_config SET value = 'x' || value WHERE name = 'privateKey'\"\n/usr/bin/pg_dump \"$@\"\n"
               "q \"UPDATE component_config SET value = substr(value, 2) WHERE name = 'privateKey'\"\n",
    "another": "#!/bin/bash\nq() { psql -Xqw -h 127.0.0.1 -c \"$1\"; }\n"
               "q \"UPDATE platform_backup.status SET run = 'x' || run\"\n/usr/bin/pg_dump \"$@\"\n"
               "q \"UPDATE platform_backup.status SET run = substr(run, 2)\"\n",
}
# What a source may have lost: the change, and its way back.
LOSSES = {
    "no realm mcp with its clients": ("UPDATE realm SET name = 'away' WHERE name = 'mcp'",
                                      "UPDATE realm SET name = 'mcp' WHERE name = 'away'"),
    # An administrator of another realm is left.
    "no users in the realm mcp": (
        "UPDATE user_entity SET realm_id = (SELECT id FROM realm WHERE name = 'master')",
        "UPDATE user_entity SET realm_id = (SELECT id FROM realm WHERE name = 'mcp')"),
    # The key is still there, passive, as after a rotation.
    "no active signing key": (
        "INSERT INTO component_config (id, component_id, name, value) SELECT md5(c.id), c.id, 'active', 'false' "
        "FROM component c JOIN realm r ON r.id = c.realm_id WHERE r.name = 'mcp' AND c.provider_id = 'rsa-generated'",
        "DELETE FROM component_config WHERE name = 'active' AND value = 'false'"),
}


def verdict(code, text, expected_code, expected):
    if code != expected_code or expected not in text:
        # The script's messages hold no data: it keeps the restore's own errors to itself.
        raise Failed(f"expected {expected!r} with status {expected_code}, got status {code}: {text.strip()[-600:]}")


class Pod:
    """The job's container: the same image, user, read-only root and folders."""
    def __init__(self, cid, password):
        # Kept here: a second thread does not see the drill's context variable.
        self.cid, self.password, self.host = cid, password, drill._endpoint.get()
        for name, text in {"backup.sh": SCRIPT, **HARM}.items():
            path = f"/shim/{name}" if name == "backup.sh" else f"/shim/{name}/pg_dump"
            docker("exec", "-i", cid, "sh", "-ec", 'mkdir -p "$(dirname "$1")"; cat > "$1"; chmod 700 "$1"', "sh", path,
                   data=text.encode())

    def sh(self, command, *env, data=b""):
        """Status and combined output of a command that may fail."""
        flags = [f for e in env for f in ("--env", e)]
        try:
            r = subprocess.run(["docker", "--host", self.host, "exec", "-i", *flags, self.cid, "bash", "-c",
                                WITH_PASSWORD + command], input=self.password + b"\n" + data, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            raise Failed("check the local Docker engine and time limits") from None
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def backup(self, harm=None, keep=7):
        path = f"PATH=/shim/{harm}:$PATH; " if harm else ""
        return self.sh(path + "bash /shim/backup.sh", f"BACKUP_KEEP={keep}")

    def restore(self, name, data=b""):
        """admin/restore.sh as the README runs it: the whole script as one argument of bash -c."""
        return self.sh("bash -c " + shlex.quote(RESTORE) + " restore " + name, data=data)

    def files(self):
        """Every name on the volume but the lock and the newest dump's name, with each file's digest."""
        code, text = self.sh("find . -type f ! -name .lock ! -name latest -exec sha256sum {} + | sort")
        if code:
            raise Failed("could not list the volume")
        return {line.split()[1][2:]: line.split()[0] for line in text.splitlines()}


def queries():
    """The monitoring query as the operator gets it."""
    text = (BASE / "database.yaml").read_text(encoding="utf-8").split("    identity_backup:\n")[1]
    return [re.search(rf'^      {key}: "(.*)"$', text, re.M).group(1) for key in ("predicate_query", "query")]


def measured(db):
    """The alert's value, read as the operator's exporter reads it: a role with pg_monitor only."""
    predicate, query = queries()
    prefix = "SET ROLE exporter; SET search_path = pg_catalog, public, pg_temp; "
    if drill.sql(db, (prefix + predicate + ";").encode(), "keycloak") != b"t":
        return None
    value = drill.sql(db, (prefix + query + ";").encode(), "keycloak")
    return int(value) if value else None


def run():
    print("backup: preparing the synthetic realm", flush=True)
    with drill.database() as (db, password):
        witness = drill.observe(db, password, REALM, seed=True)
        if not re.fullmatch(b"[0-9a-f]{64}", witness):
            raise Failed("source realm missing")
        drill.sql(db, b"INSERT INTO user_entity (id, username, realm_id, enabled, email_constraint) "
                      b"SELECT u, u, r.id, true, u FROM realm r, unnest(ARRAY['synthetic', 'second']) u WHERE r.name = 'mcp';\n"
                      b"CREATE ROLE exporter; GRANT pg_monitor TO exporter;", "keycloak")
        env = [f for e in ENV for f in ("--env", e)]
        folder = "rw,nosuid,nodev,uid=26,gid=102,mode=0700,size="
        with drill.container("container:" + db, "--read-only", "--memory", "768m", "--user", "26:102", *env,
                             "--tmpfs", "/backups:noexec," + folder + "16m", "--tmpfs", "/work:noexec," + folder + "384m",
                             "--tmpfs", "/shim:exec," + folder + "1m", drill.DATABASE, "sleep", "900") as cid:
            docker("start", cid)
            check(db, Pod(cid, password))
        if drill.observe(db, password, REALM) != witness:
            raise Failed("Keycloak does not serve the restored realm and signing keys")


def check(db, pod):
    if measured(db) is not None:
        raise Failed("a time is reported before any backup")

    print("backup: damaged and truncated dumps, before any good one", flush=True)
    for harm in ("damaged", "truncated"):
        verdict(*pod.backup(harm), 1, "the dump does not restore")
        if pod.files() or measured(db) is not None:
            raise Failed(f"a {harm} dump left a file or a time")

    print("backup: a good dump", flush=True)
    verdict(*pod.backup(), 0, "verified")
    good = pod.files()
    if sorted(re.sub(r"\d{8}T\d{6}", "T", n) for n in good) != ["keycloak-TZ.dump", "keycloak-TZ.dump.sha256"]:
        raise Failed("expected one dump and its checksum")
    name = min(good)
    newest = pod.sh("cat latest")
    if newest != (0, name + "\n"):
        raise Failed("the volume does not name the dump verified last")
    verdict(*pod.sh(f"sha256sum -c {name}.sha256"), 0, "OK")
    first = measured(db)
    if first is None:
        raise Failed("the exporter's role cannot read the backup's time")

    print("backup: a realm, its users, its active key or this run's row missing", flush=True)
    for missing, (lose, undo) in LOSSES.items():
        drill.sql(db, lose.encode(), "keycloak")
        verdict(*pod.backup(keep=1), 1, missing)
        drill.sql(db, undo.encode(), "keycloak")
    verdict(*pod.backup("without", keep=1), 1, "not as many users")
    verdict(*pod.backup("rekeyed", keep=1), 1, "signing keys are not the source's")
    verdict(*pod.backup("another", keep=1), 1, "older than the run")
    if pod.files() != good or measured(db) != first:
        raise Failed("an incomplete dump changed the good one or its time")

    print("backup: a damaged dump and a full volume beside a good one", flush=True)
    verdict(*pod.backup("damaged", keep=1), 1, "the dump does not restore")
    if pod.files() != good or measured(db) != first:
        raise Failed("a damaged dump changed the good one or its time")
    pod.sh("head -c 64M /dev/zero > filler")
    verdict(*pod.backup(keep=1), 1, "a full volume")
    pod.sh("rm filler")
    if pod.files() != good or measured(db) != first:
        raise Failed("a full volume changed the good dump or its time")

    print("backup: two runs at once, and expiry", flush=True)
    link = "keycloak-20200101T000000Z.dump"
    pod.sh(f"echo theirs > theirs; ln -s theirs {link}; ln -s theirs .{link}.part")
    with ThreadPoolExecutor() as pool:
        slow = pool.submit(pod.backup, "slow", 1)
        # Watch for its unfinished file: trying the lock itself could take it from the run.
        while pod.sh("find . -name '.keycloak-*.part' -type f | grep -q .")[0] and not slow.done():
            pass
        verdict(*pod.backup(keep=1), 1, "another backup or a restore is running")
        if len(pod.sh("find . -name 'keycloak-*.dump' -type f")[1].split()) != 1:
            raise Failed("a dump was visible before it was verified")
        verdict(*slow.result(), 0, name + " expired")
    verdict(*pod.sh(f"[ -L {link} ] && [ -L .{link}.part ] && cat theirs && rm theirs {link} .{link}.part"), 0, "theirs")
    left = pod.files()
    if len(left) != 2 or name in left or measured(db) <= first:
        raise Failed("expected only the newest dump, with a later time")
    if pod.sh("ls -A /work") != (0, ""):
        raise Failed("a throwaway database was left behind")

    print("backup: restores that must change nothing", flush=True)
    name = min(left)
    dump = docker("exec", pod.cid, "cat", f"/backups/{name}")
    damage = (b"DELETE FROM component_config; DELETE FROM user_entity; UPDATE realm SET name = 'lost' "
              b"WHERE name = 'mcp';")
    other = "keycloak-20200101T000000Z.dump"
    # A damaged dump whose checksum file is a valid one of another dump.
    pod.sh(f"echo damaged > {other}; cp {name}.sha256 {other}.sha256")
    drill.sql(db, damage, "keycloak")
    verdict(*pod.restore(other), 1, "fails its checksum")
    verdict(*pod.restore("theirs"), 1, "not a backup's name")
    sha = hashlib.sha256(dump).hexdigest()
    half = dump[:len(dump) // 2]
    verdict(*pod.restore(f"- {sha}", half), 1, "not the one named by its sha256; the database was not changed")
    verdict(*pod.restore("-", dump), 1, "name one dump")
    verdict(*pod.restore("- ''", dump), 1, "not the one named by its sha256")
    pod.sh("mkdir /shim/sum; printf '#!/bin/bash\\nexit 1\\n' > /shim/sum/sha256sum; chmod 700 /shim/sum/sha256sum")
    verdict(*pod.sh("PATH=/shim/sum:$PATH; bash -c " + shlex.quote(RESTORE) + " restore - ''", data=dump), 1,
            "cannot read the dump back; the database was not changed")
    code, text = pod.restore(f"- {hashlib.sha256(half).hexdigest()}", half)
    verdict(code, text, 1, "pg_restore failed")
    if "not changed" in text:
        raise Failed("a failed pg_restore cannot know that nothing changed")
    pod.sh(f"rm {other} {other}.sha256")
    if drill.sql(db, b"SELECT count(*) FROM realm WHERE name = 'lost';", "keycloak") != b"1":
        raise Failed("a failed restore changed the database")

    print("backup: restoring over a damaged realm, from the volume and from stdin", flush=True)
    for source, data in ((name, b""), (f"- {sha}", dump)):
        drill.sql(db, damage, "keycloak")
        verdict(*pod.restore(source, data), 0, "restore: done")
        if drill.sql(db, b"SELECT count(*) FROM user_entity;", "keycloak") != b"2":
            raise Failed("the users did not come back")

    print("backup: a restore waits for a running backup", flush=True)
    with ThreadPoolExecutor() as pool:
        slow = pool.submit(pod.backup, "slow", 7)
        while pod.sh("ls .keycloak-*.part")[0] and not slow.done():
            pass
        verdict(*pod.restore(name), 0, "restore: done")
        if not slow.done() and not pod.sh("ls .keycloak-*.part")[0]:
            raise Failed("a restore ran beside a backup")
        verdict(*slow.result(), 0, "verified")


def main(args):
    if args:
        print("backup: takes no arguments", file=sys.stderr)
        return 2
    try:
        with drill.local_engine():
            run()
    except Failed as error:
        print(f"backup: {error}", file=sys.stderr)
        return 1
    print("backup: only complete dumps became visible, and Keycloak serves the restored realm")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
