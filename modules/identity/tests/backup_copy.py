"""Run the off-cluster copy's own script against a synthetic database and a local object store,
using only pinned local images: no configuration, a good copy that a private key opens and
PostgreSQL restores, a second run, a copy cut short, a new certificate, and what must fail without
touching the alert's time. No installed system, cloud account or input files."""
from base64 import b64encode
from pathlib import Path
import hashlib
import re
import secrets
import subprocess
import sys

from modules.identity.tests import restore as drill
from modules.identity.tests.restore import Failed, docker

BASE = Path(__file__).parents[1] / "base"
SCRIPT = (BASE / "backup-copy.sh").read_text(encoding="utf-8")
RESTORE = (BASE.parent / "admin" / "restore.sh").read_text(encoding="utf-8")
# What the backup job passes to pg_dump, so these dumps hold what its dumps hold.
DUMP = re.search(r'^pg_dump -w -h "\$BACKUP_SOURCE" (-Fc .*?) -f', (BASE / "backup.sh").read_text(encoding="utf-8"), re.M)[1].split()
RCLONE = re.search(r"rclone/rclone:\S+", (BASE / "backup-copy.yaml").read_text(encoding="utf-8")).group()
SMALL = "rw,noexec,nosuid,nodev,mode=0777,size="
NAMES = ("keycloak-20260109T021700Z.dump", "keycloak-20260110T021700Z.dump")
OLD = "keycloak-20260108T021700Z.dump"
TIMES = (1767925020, 1768011420)
PORT = "127.0.0.1:9000"
CERTIFICATE = ("openssl req -x509 -newkey rsa:{bits} -keyout /keys/{name}.key -out /keys/{name}.pem -days 1 -noenc "
               "-subj /CN=drill 2>/dev/null && cat /keys/{name}.pem")


class Steps:
    """The job's containers: the same images, user, read-only root and mounts, one per step."""
    def __init__(self, tools, store, password):
        self.tools, self.store, self.password = tools, store, password
        self.host = drill._endpoint.get()
        for cid in (tools, store):
            self.put(cid, "/scripts/backup-copy.sh", SCRIPT.encode())

    def put(self, cid, path, data):
        docker("exec", "-i", cid, "sh", "-c", 'cat > "$1"', "sh", path, data=data)

    def sh(self, cid, command, *env, data=b""):
        flags = [f for e in env for f in ("--env", e)]
        try:
            r = subprocess.run(["docker", "--host", self.host, "exec", "-i", *flags, cid, "sh", "-c", command], input=data,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            raise Failed("check the local Docker engine and time limits") from None
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def secret(self, **keys):
        """The Secret as each volume shows it: a missing key is a missing file."""
        for cid, folder, names in ((self.tools, "/recipient", ("recipient.pem", "destination")),
                                   (self.store, "/destination", tuple(keys))):
            write = "".join(f"; echo {b64encode(keys[n]).decode()} | base64 -d > {folder}/{n}" for n in names if n in keys)
            if self.sh(cid, f"rm -f {folder}/*" + write)[0]:
                raise Failed("could not write the Secret's files")

    def run(self):
        """The pod: each step after the one before it, until one fails. The sealed file goes across."""
        text = ""
        sql = ("COPY_CONFIG=/recipient", "COPY_SEALED=/sealed", "PGHOST=127.0.0.1", "PGDATABASE=keycloak", "PGUSER=keycloak")
        with_password = "IFS= read -r PGPASSWORD; export PGPASSWORD; sh /scripts/backup-copy.sh "
        for step in ("want", "seal", "copy", "record"):
            if step in ("want", "record"):
                code, out = self.sh(self.tools, with_password + step, *sql, data=self.password + b"\n")
            elif step == "seal":
                code, out = self.sh(self.tools, "rm -f /sealed/*; sh /scripts/backup-copy.sh seal", "COPY_CONFIG=/recipient",
                                    "COPY_BACKUPS=/backups", "COPY_SEALED=/sealed")
                self.sh(self.store, "rm -f /sealed/*")
                if code == 0:
                    # None without a Secret.
                    path = docker("exec", self.tools, "sh", "-c", "ls /sealed/keycloak-*.cms 2>/dev/null || true").decode().strip()
                    if path:
                        self.put(self.store, path, docker("exec", self.tools, "cat", path))
            else:
                code, out = self.sh(self.store, "sh /scripts/backup-copy.sh copy", "COPY_CONFIG=/destination",
                                    "COPY_SEALED=/sealed", "HOME=/nowhere")
            text += out
            if code:
                return code, text
        return 0, text

    def objects(self):
        """What the store holds, with each object's digest."""
        code, text = self.sh(self.store, "cd /store/backups && for f in *; do [ ! -f \"$f\" ] || sha256sum \"$f\"; done")
        if code:
            raise Failed("could not list the store")
        return {line.split()[1]: line.split()[0] for line in text.splitlines()}


def verdict(result, expected_code, expected):
    code, text = result
    if code != expected_code or expected not in text:
        raise Failed(f"expected {expected!r} with status {expected_code}, got status {code}: {text.strip()[-600:]}")


def measured(db):
    """The alert's value, read as the operator's exporter reads it: a role with pg_monitor only."""
    text = (BASE / "database.yaml").read_text(encoding="utf-8").split("    identity_backup_copy:\n")[1]
    predicate, query = (re.search(rf'^      {key}: "(.*)"$', text, re.M).group(1) for key in ("predicate_query", "query"))
    prefix = "SET ROLE exporter; SET search_path = pg_catalog, public, pg_temp; "
    if drill.sql(db, (prefix + predicate + ";").encode(), "keycloak") != b"t":
        return None
    return int(drill.sql(db, (prefix + query + ";").encode(), "keycloak"))


def run():
    print("copy: preparing a database, two dumps and an object store", flush=True)
    access, key = secrets.token_hex(10), secrets.token_hex(20)
    with drill.database() as (db, password):
        drill.sql(db, b"CREATE TABLE people (name text); INSERT INTO people SELECT 'synthetic ' || n FROM "
                      b"generate_series(1, 5000) n; ALTER TABLE people OWNER TO keycloak;\n"
                      b"CREATE ROLE exporter; GRANT pg_monitor TO exporter;", "keycloak")
        network = "container:" + db
        folders = [f for path in ("/recipient", "/backups", "/sealed", "/scripts", "/keys", "/tmp")
                   for f in ("--tmpfs", f"{path}:{SMALL}16m")]
        stores = [f for path in ("/destination", "/sealed", "/scripts", "/store", "/tmp")
                  for f in ("--tmpfs", f"{path}:{SMALL}32m")]
        with drill.container(network, "--read-only", "--memory", "128m", "--user", "26:102", *folders,
                             drill.DATABASE, "sleep", "600") as tools, \
                drill.container(network, "--read-only", "--memory", "256m", "--user", "26:102", *stores,
                                "--env", f'RCLONE_AUTH_KEY="{access},{key}"', "--entrypoint", "sh", RCLONE, "-c",
                                f"mkdir /store/backups && exec rclone serve s3 --addr {PORT} --config /tmp/none /store") as store:
            docker("start", tools)
            docker("start", store)
            check(db, Steps(tools, store, password), access, key)


def check(db, steps, access, key):
    def conf(secret):
        return (f"[offsite]\ntype = s3\nprovider = Rclone\nendpoint = http://{PORT}\naccess_key_id = {access}\n"
                f"secret_access_key = {secret}\nno_check_bucket = true\n").encode()

    def certificate(name, bits=3072):
        return docker("exec", steps.tools, "sh", "-c", CERTIFICATE.format(name=name, bits=bits))

    def dump(name):
        body = docker("exec", db, "pg_dump", "-h", "/work", *DUMP, "keycloak")
        steps.put(steps.tools, "/backups/" + name, body)
        steps.put(steps.tools, "/backups/" + name + ".sha256", f"{hashlib.sha256(body).hexdigest()}  {name}\n".encode())
        return body

    def people():
        return drill.sql(db, b"SELECT count(*) FROM people;", "keycloak")

    def restored(name):
        """Bring a dump back as the operator does, with the module's own script."""
        steps.put(steps.tools, "/scripts/restore.sh", RESTORE.encode())
        env = ("PGHOST=127.0.0.1", "PGUSER=keycloak", "BACKUP_WORK=/tmp")
        verdict(steps.sh(steps.tools, "IFS= read -r PGPASSWORD; export PGPASSWORD; touch /backups/.lock; cd /backups && "
                                      f"bash /scripts/restore.sh {name}", *env, data=steps.password + b"\n"), 0, "restore: done")

    first, second = certificate("first"), certificate("second")
    good = {"recipient.pem": first, "destination": b"offsite:backups\n", "rclone.conf": conf(key)}

    # As the backup job made them before this one existed, with the job's own row.
    drill.sql(db, b"SET ROLE keycloak; CREATE SCHEMA platform_backup; CREATE TABLE platform_backup.status (run text);", "keycloak")
    before = docker("exec", db, "pg_dump", "-h", "/work", "-Fc", "keycloak")

    print("copy: not configured, then configured before any backup", flush=True)
    verdict(steps.run(), 0, "so no copy is made")
    if measured(db) is not None:
        raise Failed("a time is reported though nobody asked for copies")
    steps.secret(**good)
    verdict(steps.run(), 1, "no verified backup yet")
    asked = measured(db)
    if asked is None or asked < TIMES[1]:
        raise Failed("a copy that never arrives would not be overdue")
    # Later failures do not move that time, or the alert would wait forever.
    drill.sql(db, b"UPDATE platform_copy.status SET wanted_at = '2026-01-01T00:00:00Z';", "keycloak")
    verdict(steps.run(), 1, "no verified backup yet")
    if measured(db) != 1767225600:
        raise Failed("a failed run moved the time copies were asked for")

    print("copy: a good copy, opened with the private key and restored", flush=True)
    dump(NAMES[0])
    steps.put(steps.tools, "/backups/keycloak-20270101T000000Z.dump.damaged", b"set aside")
    steps.put(steps.tools, "/backups/.keycloak-20270101T000000Z.dump.part", b"unfinished")
    verdict(steps.run(), 0, "is at the destination")
    if measured(db) != TIMES[0] or len(steps.objects()) != 1:
        raise Failed("expected one copy and the time of its data")
    body = dump(NAMES[1])
    verdict(steps.run(), 0, NAMES[1])
    held = steps.objects()
    if measured(db) != TIMES[1] or len(held) != 2:
        raise Failed("expected the newest dump beside the older copy")
    copy = docker("exec", steps.store, "cat", "/store/backups/" + max(held))
    if b"PGDMP" in copy or b"PGDMP" not in body:
        raise Failed("the copy is readable")
    steps.put(steps.tools, "/tmp/copy.cms", copy)
    opened = docker("exec", steps.tools, "openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-in", "/tmp/copy.cms",
                    "-inkey", "/keys/first.key")
    if opened != body:
        raise Failed("the opened copy is not the dump")
    drill.sql(db, b"DELETE FROM people;", "keycloak")
    steps.put(steps.tools, "/backups/" + NAMES[1], opened)
    restored(NAMES[1])
    if people() != b"5000" or measured(db) != TIMES[1]:
        raise Failed("the copy did not bring the data back, or moved the alert's time")
    # A backup from before copies existed restores as well, and leaves what is known about the copies.
    steps.put(steps.tools, "/backups/" + OLD, before)
    steps.put(steps.tools, f"/backups/{OLD}.sha256", f"{hashlib.sha256(before).hexdigest()}  {OLD}\n".encode())
    drill.sql(db, b"DELETE FROM people;", "keycloak")
    restored(OLD)
    if people() != b"5000" or measured(db) != TIMES[1]:
        raise Failed("an older backup did not restore, or moved the alert's time")
    steps.put(steps.tools, "/tmp/copy.cms", copy[:len(copy) // 2] + b"changed" + copy[len(copy) // 2 + 7:])
    for name, why in (("first", "a changed copy opens"), ("second", "another key opens the copy")):
        if name == "second":
            steps.put(steps.tools, "/tmp/copy.cms", copy)
        if steps.sh(steps.tools, "openssl cms -decrypt -binary -inform DER -in /tmp/copy.cms -out /tmp/x "
                                 f"-inkey /keys/{name}.key")[0] == 0:
            raise Failed(why)

    print("copy: a second run, and a new certificate", flush=True)
    verdict(steps.run(), 0, "is at the destination")
    if steps.objects() != held:
        raise Failed("a second run changed a copy")
    steps.secret(**{**good, "recipient.pem": second})
    verdict(steps.run(), 0, "is at the destination")
    after = steps.objects()
    if len(after) != 3 or {n: after[n] for n in held} != held:
        raise Failed("a new certificate should add a copy and change none")

    print("copy: what must fail and leave the time alone", flush=True)
    drill.sql(db, b"UPDATE platform_copy.status SET copied_data_at = 'epoch';", "keycloak")
    weak, private = certificate("weak", 2048), docker("exec", steps.tools, "cat", "/keys/first.key")
    for change, message in (
            ({"recipient.pem": weak}, "RSA key of 3072 bits"), ({"recipient.pem": b"text\n"}, "RSA key of 3072 bits"),
            ({"recipient.pem": first + private}, "holds a private key"), ({"recipient.pem": None}, "lacks one of"),
            ({"destination": None}, "lacks one of"), ({"rclone.conf": None}, "lacks one of"),
            ({"backup-key.pem": private}, "holds backup-key.pem, which"),
            ({"destination": b"/store/backups"}, "destination must be"), ({"destination": b"offsite:"}, "destination must be"),
            ({"destination": b":local:/store/backups"}, "destination must be"),
            ({"rclone.conf": conf("0" * 40)}, "cannot read the destination"),
            ({"rclone.conf": conf(key).replace(b":9000", b":9")}, "cannot read the destination")):
        steps.secret(**{k: v for k, v in {**good, **change}.items() if v is not None})
        code, text = steps.run()
        verdict((code, text), 1, message)
        if key in text or "PRIVATE KEY" in text:
            raise Failed("a secret reached the log")
        if measured(db) != 0:
            raise Failed(f"a failed run counted as a copy: {message}")
    steps.secret(**good)

    print("copy: a copy cut short, and two runs at once", flush=True)
    steps.sh(steps.store, f"truncate -s 100 /store/backups/{max(held)}")
    cut = steps.objects()
    verdict(steps.run(), 0, "is at the destination")
    now = steps.objects()
    if len(now) != len(cut) + 1 or {n: now[n] for n in cut} != cut:
        raise Failed("a copy cut short should stay, with a whole one beside it")
    # A run that ends late leaves the newer time; a time from a wrong clock goes back.
    for held_time, expected in (("'2026-03-01T00:00:00Z'", 1772323200), ("now() + interval '1 day'", TIMES[1])):
        drill.sql(db, f"UPDATE platform_copy.status SET copied_data_at = {held_time};".encode(), "keycloak")
        verdict(steps.run(), 0, "is at the destination")
        if measured(db) != expected:
            raise Failed(f"a time of {held_time} became {measured(db)}")
    # Two runs that both saw no copy: each writes a name of its own.
    names = set()
    for _ in range(2):
        verdict(steps.sh(steps.tools, "rm -f /sealed/*; sh /scripts/backup-copy.sh seal", "COPY_CONFIG=/recipient",
                         "COPY_BACKUPS=/backups", "COPY_SEALED=/sealed"), 0, "sealed for certificate")
        names.add(docker("exec", steps.tools, "sh", "-c", "ls /sealed/keycloak-*.cms"))
    if len(names) != 2:
        raise Failed("two runs would write the same name")
    drill.sql(db, b"UPDATE platform_copy.status SET copied_data_at = 'epoch';", "keycloak")
    steps.sh(steps.tools, f"echo more >> /backups/{NAMES[1]}")
    verdict(steps.run(), 1, "fails its checksum")
    if measured(db) != 0 or steps.objects() != now:
        raise Failed("a damaged dump counted as a copy")


def main(args):
    if args:
        print("copy: takes no arguments", file=sys.stderr)
        return 2
    try:
        with drill.local_engine():
            run()
    except Failed as error:
        print(f"copy: {error}", file=sys.stderr)
        return 1
    print("copy: copies left the pod encrypted, only the private key opened them, and the data came back")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
