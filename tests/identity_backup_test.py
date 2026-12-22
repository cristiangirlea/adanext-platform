"""The identity module's scheduled backup: its manifests as rendered, and its script run with stand-ins
for the database tools. tests/backup.py in the module runs the same script against the real ones."""
import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402
from support import ROOT, find_bash, run  # noqa: E402

IDENTITY = os.path.join(ROOT, "modules", "identity")
SCRIPT = os.path.join(IDENTITY, "base", "backup.sh")
LABELS = {"app": "keycloak-backup"}
NAME = "keycloak-20260110T021700Z.dump"

# Stand-ins, in front of the real tools. FAKE names what goes wrong, STATE is a folder of facts.
STUBS = {
    "date": '[ "$FAKE" != time ] || exit 1\necho 20260110T021700Z',
    "basename": '[ "$FAKE" != base ] || exit 1\nexec /usr/bin/basename "$@"',
    "sleep": "exit 0",
    "flock": '[ ! -e "$STATE/locked" ]',
    # The volume's last chance to refuse data already written.
    "sync": '[ "$FAKE" != "sync $(basename "$1" | sed "s/.*dump//")" ]',
    "mv": '[ "$FAKE" = publish ] && [ "$2" = "' + NAME + '" ] && exit 1\nexec /usr/bin/mv "$@"',
    "rm": 'case "$FAKE $*" in "expire -f keycloak-"*.dump) exit 1 ;; "clean -f keycloak-"*) exit 1 ;; esac\nexec /usr/bin/rm "$@"',
    "initdb": '[ "$FAKE" != initdb ] || exit 1\nmkdir "$2"',
    "pg_ctl": 'echo "$*" >> "$STATE/pg_ctl"\ncase "$*" in *start*) cat "$2/postgresql.conf" > "$STATE/conf"; '
              '[ "$FAKE" != server ] ;; esac',
    "pg_dump": 'touch "$STATE/dumped"\nwhile [ "$1" != -f ]; do shift; done\ncase "$FAKE" in\n'
               '  dump) echo GOO > "$2"; exit 1 ;;\n  corrupt) echo BAD > "$2" ;;\n  *) echo GOOD > "$2" ;;\nesac',
    "pg_restore": 'for file; do :; done\n[ "$FAKE" != alter ] || echo more >> "$file"\ngrep -q GOOD "$file" && exit\n'
                  "echo 'error: COPY failed for table \"credential\": secret-hash' >&2\nexit 1",
    # The realm's facts: clients|users|active signing providers. The source gains a user while it is
    # dumped; the restored copy has them all unless FAKE says otherwise.
    "psql": r"""
case "$*" in
  *"-h primary"*)
    sql=$(cat)
    case "$sql" in
      *INSERT*) [ "$FAKE" != primary ] || exit 2; for a; do case "$a" in run=*) echo "$a" > "$STATE/run" ;; esac; done ;;
      *UPDATE*) [ "$FAKE" != record ] || exit 2; [ "$FAKE" != lost ] || exit 0; touch "$STATE/recorded"; echo recorded ;;
    esac ;;
  *"-h source"*"FROM platform_backup"*) [ "$FAKE" = stale ] && file=previous || file=run
    read -r line < "$STATE/$file"; echo "${line#run=}" ;;
  *"-h source"*) [ -e "$STATE/dumped" ] && echo "5|3|k1" || echo "5|2|k1" ;;
  *"FROM platform_backup"*) [ "$FAKE" != old ] && sed s/run=// "$STATE/run" || echo older ;;
  *public.client*)
    case "$FAKE" in
      realm) echo "0|0|" ;; users) echo "5|0|k1" ;; keys) echo "5|2|" ;; tables) exit 1 ;;
      fewer) echo "5|1|k1" ;; more) echo "5|4|k1" ;; other) echo "5|2|k2" ;; *) echo "5|3|k1" ;;
    esac ;;
esac""",
}


# What goes wrong before a dump is published, and what the run says.
FAILURES = {
    "primary": "cannot write the run's row",
    "stale": "does not show the primary's current data",
    "dump": "the dump failed (a full volume, or the database)",
    "sync .part": "the dump did not reach the volume",
    "initdb": "cannot create the throwaway database",
    "server": "the throwaway database does not start",
    "corrupt": 'the dump does not restore for table "credential"',
    "old": "it is older than the run",
    "realm": "has no realm mcp with its clients",
    "users": "has no users",
    "keys": "has no active signing key",
    "tables": "lacks Keycloak's tables",
    "fewer": "not as many users",
    "more": "not as many users",
    "other": "signing keys are not the source's",
    "alter": "the dump changed on the volume",
    "sync .part.sha256": "cannot publish the dump",
    "publish": "cannot publish the dump",
}


class ScriptTest(unittest.TestCase):
    def runTest(self):
        """Lets failure() make a case of its own."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = temporary.name.replace("\\", "/")
        for folder in ("bin", "state", "work", "volume"):
            os.mkdir(os.path.join(self.root, folder))
        for name, body in STUBS.items():
            path = os.path.join(self.root, "bin", name)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("#!/usr/bin/env bash\n" + body + "\n")
            os.chmod(path, 0o755)

    def backup(self, fake="", keep=3):
        # PATH is set inside bash: Git Bash puts its own folders before an inherited one.
        r = run([find_bash(), "-c", 'PATH="$(cd "$1/bin" && pwd):$PATH" exec bash "$2"', "backup", self.root,
                 SCRIPT.replace("\\", "/")], cwd=ROOT,
                env={"BACKUP_DIR": self.root + "/volume", "BACKUP_WORK": self.root + "/work", "BACKUP_KEEP": str(keep),
                     "BACKUP_PRIMARY": "primary", "BACKUP_SOURCE": "source", "PGDATABASE": "keycloak",
                     "STATE": self.root + "/state", "FAKE": fake})
        return r.returncode, r.stdout + r.stderr

    def put(self, stamp, text="GOOD\n", total=None):
        name = f"keycloak-{stamp}.dump"
        self.write(name, text)
        self.write(name + ".sha256", f"{total or hashlib.sha256(text.encode()).hexdigest()}  {name}\n")
        return name

    def write(self, name, text):
        with open(os.path.join(self.root, "volume", name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def files(self):
        return sorted(f for f in os.listdir(os.path.join(self.root, "volume")) if f not in (".lock", "latest"))

    def latest(self):
        path = os.path.join(self.root, "volume", "latest")
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            return f.read()

    def state(self, name):
        path = os.path.join(self.root, "state", name)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as f:
            return f.read()

    def fact(self, name, text):
        with open(os.path.join(self.root, "state", name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text + "\n")

    def assertClean(self):
        """No throwaway database and no unfinished file is left."""
        self.assertEqual(os.listdir(os.path.join(self.root, "work")), [])
        self.assertFalse([f for f in self.files() if f.startswith(".")])

    def test_a_good_dump_gets_its_name_its_checksum_and_its_row(self):
        code, text = self.backup()
        self.assertEqual((code, text), (0, f"backup: {NAME} verified\n"))
        self.assertEqual(self.files(), [NAME, NAME + ".sha256"])
        with open(os.path.join(self.root, "volume", NAME + ".sha256"), encoding="utf-8") as f:
            self.assertEqual(f.read(), hashlib.sha256(b"GOOD\n").hexdigest() + f"  {NAME}\n")
        self.assertRegex(self.state("run"), "^run=[0-9a-f]{32}\n$")
        self.assertIsNotNone(self.state("recorded"))
        # What the copies outside the cluster send.
        self.assertEqual(self.latest(), NAME + "\n")
        self.assertClean()

    def test_the_throwaway_server_has_no_tcp_port_and_is_stopped(self):
        self.backup()
        self.assertIn("listen_addresses = ''\nunix_socket_directories = '", self.state("conf"))
        self.assertRegex(self.state("pg_ctl").splitlines()[-1], "-m immediate stop$")

    def test_every_failure_before_publishing_keeps_the_old_dumps_and_their_time(self):
        with ThreadPoolExecutor(6) as pool:
            results = {fake: pool.submit(self.failure, fake) for fake in FAILURES}
        for fake, result in results.items():
            with self.subTest(fake=fake):
                code, text, before, after, recorded, work = result.result()
                self.assertEqual(code, 1, text)
                self.assertIn(FAILURES[fake], text)
                self.assertNotIn("secret-hash", text)
                # Only a failed rename may leave its checksum, which the next run removes.
                self.assertEqual([f for f in after if f != NAME + ".sha256" or fake != "publish"], before)
                self.assertIsNone(recorded)
                self.assertEqual(work, [])

    def test_naming_the_newest_dump_enters_no_folder(self):
        folder = os.path.join(self.root, "volume", "latest")
        os.mkdir(folder)
        code, text = self.backup()
        self.assertEqual((code, os.listdir(folder)), (1, []))
        self.assertIn("cannot publish", text)

    def test_naming_the_newest_dump_follows_no_link(self):
        old = self.put("20260109T021700Z")
        volume = os.path.join(self.root, "volume")
        try:
            os.symlink(old, os.path.join(volume, ".latest.part"))
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:    # Windows: this account may not create links
                raise
            self.skipTest("this account may not create links")
        self.assertEqual(self.backup()[0], 0)
        self.assertEqual(self.latest(), NAME + "\n")
        with open(os.path.join(volume, old), encoding="utf-8") as f:
            self.assertEqual(f.read(), "GOOD\n")

    def test_a_failed_run_leaves_the_newest_dump_s_name(self):
        self.write("latest", "keycloak-20260109T021700Z.dump\n")
        for fake in FAILURES:
            with self.subTest(fake=fake):
                self.assertEqual(self.backup(fake)[0], 1)
                self.assertEqual(self.latest(), "keycloak-20260109T021700Z.dump\n")

    @staticmethod
    def failure(fake):
        """One failing run in folders of its own: status, output, files before and after, row, scratch."""
        case = ScriptTest()
        case.setUp()
        try:
            # keep=1: a run that expired dumps before it succeeded would remove one of these.
            for stamp in ("20260108T021700Z", "20260109T021700Z"):
                case.put(stamp)
            case.fact("previous", "older")
            before = case.files()
            code, text = case.backup(fake, keep=1)
            return code, text, before, case.files(), case.state("recorded"), os.listdir(os.path.join(case.root, "work"))
        finally:
            case.doCleanups()

    def test_a_second_run_fails_and_touches_nothing_of_the_first(self):
        self.write(f".{NAME}.part", "being written")
        with open(os.path.join(self.root, "state", "locked"), "w", encoding="utf-8"):
            pass
        code, text = self.backup()
        self.assertEqual((code, text), (1, "backup: another backup or a restore is running\n"))
        self.assertEqual(self.files(), [f".{NAME}.part"])
        self.assertIsNone(self.state("run"))

    def test_a_repeated_time_does_not_let_an_earlier_run_s_row_pass(self):
        # The clock went back to a failed run's second, and the read service still shows its row.
        self.assertEqual(self.backup("dump")[0], 1)
        self.fact("previous", self.state("run").strip()[len("run="):])
        code, text = self.backup("stale")
        self.assertEqual(code, 1, text)
        self.assertIn("does not show the primary's current data", text)
        self.assertEqual(self.files(), [])

    def test_swapped_checksums_do_not_vouch_for_a_damaged_dump(self):
        good, bad = self.put("20260108T021700Z", "GOOD a\n"), self.put("20260109T021700Z", "GOOD b\n")
        volume = os.path.join(self.root, "volume")
        os.replace(f"{volume}/{bad}.sha256", f"{volume}/swap")
        with open(f"{volume}/{good}.sha256", encoding="utf-8") as f:
            self.write(bad + ".sha256", f.read())
        os.remove(f"{volume}/swap")
        self.write(bad, "damaged")
        code, text = self.backup(keep=2)
        self.assertEqual(code, 0, text)
        self.assertEqual([f for f in self.files() if not f.endswith(".sha256")], [good, bad + ".damaged", NAME])

    def test_a_checksum_with_a_second_entry_does_not_count(self):
        name = self.put("20260109T021700Z")
        with open(os.path.join(self.root, "volume", name + ".sha256"), "a", encoding="utf-8", newline="\n") as f:
            f.write("0" * 64 + "  other\n")
        self.assertEqual(self.backup()[0], 0)
        self.assertIn(name + ".damaged", self.files())

    def test_files_it_did_not_name_are_never_touched(self):
        others = ["keycloak-ABCDEFGHTIJKLMNZ.dump", "keycloak-20260101T021700Z copy.dump", ".keycloak-mine.part",
                  "keycloak-mine.dump.sha256", "keycloak-20260101T021700Z.dump.old", "copy.dump"]
        for name in others:
            self.write(name, "mine")
        os.mkdir(os.path.join(self.root, "volume", "keycloak-20260102T021700Z.dump"))
        broken = self.put("20260109T021700Z", total="0" * 64)
        self.write(broken + ".damaged", "an earlier one")
        code, text = self.backup(keep=1)
        self.assertEqual(code, 0, text)
        left = self.files()
        for name in others + ["keycloak-20260102T021700Z.dump", broken + ".damaged", broken + ".damaged.1"]:
            self.assertIn(name, left)
        with open(os.path.join(self.root, "volume", broken + ".damaged"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "an earlier one")

    def test_links_are_neither_followed_nor_removed(self):
        target = os.path.join(self.root, "target")
        with open(target, "w", encoding="utf-8") as f:
            f.write("theirs")
        links = ["keycloak-20260103T021700Z.dump", ".keycloak-20260103T021700Z.dump.part", "keycloak-20260104T021700Z.dump.sha256"]
        try:
            for name in links:
                os.symlink(target, os.path.join(self.root, "volume", name))
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:    # Windows: this account may not create links
                raise
            self.skipTest("this account may not create links; tests/backup.py in the module covers them")
        self.assertEqual(self.backup(keep=1)[0], 0)
        self.assertEqual([n for n in links if os.path.islink(os.path.join(self.root, "volume", n))], links)
        with open(target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "theirs")

    def test_a_name_that_cannot_be_read_changes_nothing(self):
        kept = self.put("20260109T021700Z")
        for fake, said in (("time", "cannot read the time"), ("base", f"cannot read the name of {kept}.sha256")):
            with self.subTest(fake=fake):
                code, text = self.backup(fake)
                self.assertEqual((code, text), (1, f"backup: {said}\n"))
                self.assertEqual(self.files(), [kept, kept + ".sha256"])
                self.assertIsNone(self.state("run"))

    def test_a_cleanup_that_fails_ends_the_run(self):
        self.write("keycloak-20260109T021700Z.dump.sha256", "x")
        code, text = self.backup("clean")
        self.assertEqual(code, 1, text)
        self.assertIn("cannot remove keycloak-20260109T021700Z.dump.sha256", text)
        self.assertIsNone(self.state("run"))

    def test_what_a_killed_run_left_is_removed_and_other_files_stay(self):
        for name in (".keycloak-20260109T021700Z.dump.part", ".keycloak-20260109T021700Z.dump.part.sha256",
                     "keycloak-20260109T021700Z.dump.sha256", "notes.txt", "keycloak.dump"):
            self.write(name, "x")
        self.assertEqual(self.backup(keep=1)[0], 0)
        self.assertEqual(self.files(), sorted([NAME, NAME + ".sha256", "notes.txt", "keycloak.dump"]))

    def test_the_newest_dumps_are_kept_and_the_rest_expire(self):
        old = [self.put(f"2026010{d}T021700Z") for d in range(5, 10)]
        code, text = self.backup(keep=3)
        self.assertEqual(code, 0, text)
        self.assertEqual([f for f in self.files() if f.endswith(".dump")], old[-2:] + [NAME])
        self.assertEqual(len(self.files()), 6)
        for name in old[:3]:
            self.assertIn(f"{name} expired", text)

    def test_the_new_dump_survives_a_clock_that_went_back(self):
        later = [self.put(f"2027010{d}T021700Z") for d in (1, 2)]
        self.assertEqual(self.backup(keep=2)[0], 0)
        self.assertEqual([f for f in self.files() if f.endswith(".dump")], [NAME, later[1]])
        self.assertEqual(self.latest(), NAME + "\n", "the dump verified last, not the name that sorts last")
        self.assertEqual(self.backup(keep=2)[0], 1, "a name that exists is not overwritten")

    def test_a_stored_dump_that_fails_its_checksum_neither_counts_nor_is_deleted(self):
        good = self.put("20260107T021700Z")
        changed = self.put("20260108T021700Z", total="0" * 64)
        bare = self.put("20260109T021700Z")
        os.remove(os.path.join(self.root, "volume", bare + ".sha256"))
        code, text = self.backup(keep=2)
        self.assertEqual(code, 0, text)
        self.assertEqual([f for f in self.files() if not f.endswith(".sha256")],
                         [good, changed + ".damaged", bare + ".damaged", NAME])
        self.assertIn(f"{changed} fails its checksum", text)

    def test_a_failure_after_publishing_is_reported_and_keeps_the_dump(self):
        for fake, message in {"record": "the primary did not record it", "lost": "the primary lost this run's row",
                              "expire": "an older dump could not be removed"}.items():
            with self.subTest(fake=fake):
                old = self.put("20260109T021700Z")
                code, text = self.backup(fake, keep=1)
                self.assertEqual(code, 1, text)
                self.assertIn(f"{NAME} is kept, but {message}", text)
                self.assertIn(NAME, self.files())
                self.assertEqual(old in self.files(), fake == "expire")
                # The backup itself is good, so its time counts even when an old one would not go.
                self.assertEqual(self.state("recorded") is not None, fake == "expire")
                self.assertClean()
                for suffix in ("", ".sha256"):
                    os.remove(os.path.join(self.root, "volume", NAME + suffix))

    def test_flux_changes_nothing_in_the_script(self):
        with open(SCRIPT, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("${", text)
        self.assertNotIn("$$", text)


# kubectl and flux as the README's blocks call them; each call is logged.
CONSOLE = {
    "sleep": "exit 0",
    # A new key asks for a passphrase first; the files are opened before that.
    "openssl": 'while [ "$#" -gt 1 ]; do case "$1" in -keyout | -out) echo "$FAKE" > "$2" ;; esac; shift; done',
    "date": 'echo "${NOW:-1}"',
    "flux": 'echo "flux $*" >> "$STATE/calls"',
    "kubectl": r"""
echo "$*" >> "$STATE/calls"
case "$*" in
  *"get job"*)
    n=0; [ ! -e "$STATE/polls" ] || read -r n < "$STATE/polls"
    n=$((n + 1)); echo "$n" > "$STATE/polls"
    [ "$n" -ge "$POLLS" ] || exit 0
    [ "$FAKE" = failed ] && echo "FailureTarget Failed" || echo "SuccessCriteriaMet Complete" ;;
  *"reader -- cat "*.sha256)
    f="${@: -1}"; f="${f%.sha256}"; [ "$FAKE" = swapped ] && body=other || body=dump
    echo "$(printf %s "$body" | sha256sum | cut -d ' ' -f 1)  $f" ;;
  *"reader -- cat "*) printf dump ;;
  *--all-containers*)
    # Like the real one, it stops at the first container that never started, unless told to go on.
    [ "$FAKE" = failed ] || { echo "copy: is at the destination"; exit 0; }
    [[ "$*" == *--ignore-errors* ]] && echo "copy: why it failed" || exit 1 ;;
  *exec*) [ "$FAKE" != restore ] ;;
  *"wait --for=delete"*) [ "$FAKE" != stop ] ;;
esac""",
}


class ReadmeTest(unittest.TestCase):
    """The README's own blocks, run as pasted, with stand-ins for the cluster."""
    def block(self, marker, fake="", polls=1, cwd=ROOT, **more):
        with open(os.path.join(IDENTITY, "README.md"), encoding="utf-8") as f:
            text, = [b for b in re.findall(r"```sh\n(.*?)```", f.read(), re.S) if marker in b]
        with tempfile.TemporaryDirectory() as root:
            for name, body in CONSOLE.items():
                with open(os.path.join(root, name), "w", encoding="utf-8", newline="\n") as f:
                    f.write("#!/usr/bin/env bash\n" + body + "\n")
                os.chmod(os.path.join(root, name), 0o755)
            r = run([find_bash(), "-c", 'PATH="$(cd "$1" && pwd):$PATH"\nname=' + NAME + "\n" + text, "readme",
                     root.replace("\\", "/")], cwd=cwd,
                    env={"STATE": root.replace("\\", "/"), "FAKE": fake, "POLLS": str(polls), **more})
            path = os.path.join(root, "calls")
            calls = ""
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    calls = f.read()
        return r.returncode, r.stdout + r.stderr, calls

    def test_a_manual_backup_waits_past_ten_minutes_and_keeps_a_failure(self):
        code, text, _ = self.block('cronjob/keycloak-backup "$job"', polls=130)      # 5 seconds each
        self.assertEqual((code, text), (0, "backup complete\n"))
        code, text, calls = self.block('cronjob/keycloak-backup "$job"', "failed")
        self.assertEqual(code, 1, text)
        self.assertIn("backup FAILED", text)
        self.assertIn("logs --prefix", calls)

    def test_the_first_copy_outside_shows_its_log_also_when_it_fails(self):
        for fake, expected in (("", (0, "copy: is at the destination\ncopy job complete\n")), ("failed", (1, "copy: why it failed\ncopy job FAILED\n"))):
            code, text, _ = self.block("cronjob/keycloak-backup-copy", fake, polls=2)
            self.assertEqual((code, text), expected)

    def test_a_new_key_never_replaces_an_older_one(self):
        with tempfile.TemporaryDirectory() as here:
            for now, key, expected in (("1", "old", 0), ("1", "new", 1), ("2", "new", 0)):
                self.assertEqual(self.block("-newkey", key, cwd=here, NOW=now)[0], expected)
            for folder, key in (("backup-key-1", "old\n"), ("backup-key-2", "new\n")):
                for name in ("backup-key.pem", "recipient.pem"):
                    with open(os.path.join(here, folder, name), encoding="utf-8") as f:
                        self.assertEqual(f.read(), key)

    def test_copying_out_checks_the_copy_and_never_overwrites_one(self):
        with tempfile.TemporaryDirectory() as here:
            code, text, _ = self.block("copied and checked", "copy", cwd=here)
            self.assertEqual((code, text), (0, "copied and checked\n"))
            folder, = os.listdir(here)
            dump, = [n for n in os.listdir(os.path.join(here, folder)) if n.endswith(".dump")]
            path = os.path.join(here, folder, dump)
            with open(path, "w", encoding="utf-8") as f:
                f.write("mine")
            code, text, _ = self.block("copied and checked", "copy", cwd=here)
            self.assertNotEqual(code, 0)
            self.assertNotIn("copied and checked", text)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "mine")
            # A folder of the same name elsewhere, where a plain cd would go first.
            with tempfile.TemporaryDirectory() as other:
                code, _, _ = self.block("copied and checked", "copy", cwd=other, CDPATH=here.replace("\\", "/"))
                self.assertEqual((code, len(os.listdir(os.path.join(other, folder)))), (0, 2))
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "mine")
        with tempfile.TemporaryDirectory() as here:
            code, text, _ = self.block("copied and checked", "swapped", cwd=here)
            self.assertNotEqual(code, 0)
            self.assertNotIn("copied and checked", text)

    def test_a_restore_that_stops_early_is_not_reported_and_starts_nothing(self):
        code, text, calls = self.block("RESTORED")
        self.assertEqual(code, 0, text)
        self.assertIn(f"RESTORED {NAME}", text)
        self.assertIn('"suspend":true', calls)
        self.assertNotIn("--replicas=2", calls)
        for fake in ("stop", "restore"):
            with self.subTest(fake=fake):
                code, text, calls = self.block("RESTORED", fake)
                self.assertNotEqual(code, 0)
                self.assertNotIn("RESTORED", text)
                self.assertEqual("exec -i" in calls, fake == "restore")
        # Outside the repository there is no restore script: nothing may run, least of all an empty one.
        with tempfile.TemporaryDirectory() as elsewhere:
            code, text, calls = self.block("RESTORED", cwd=elsewhere)
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, "")


class ManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = rendered.render(os.path.join(IDENTITY, "profiles", "local"))
        cls.cron = rendered.find(cls.docs, "CronJob", "keycloak-backup", "keycloak")["spec"]
        cls.job = cls.cron["jobTemplate"]["spec"]
        cls.pod = cls.job["template"]["spec"]
        cls.container, = cls.pod["containers"]
        with open(os.path.join(IDENTITY, "admin", "backup-reader.yaml"), encoding="utf-8") as f:
            cls.reader = f.read()

    def policy(self, name):
        return rendered.find(self.docs, "NetworkPolicy", name, "keycloak")["spec"]

    def test_runs_do_not_overlap_or_hang_and_a_missed_one_is_made_up(self):
        self.assertEqual(self.cron["concurrencyPolicy"], "Forbid")
        self.assertRegex(self.cron["schedule"], r"^\d+ \d+ \* \* \*$")
        self.assertNotIn("startingDeadlineSeconds", self.cron)
        self.assertLessEqual(self.job["activeDeadlineSeconds"], 3600)
        self.assertEqual(self.pod["restartPolicy"], "Never")

    def test_the_alert_allows_a_day_and_the_longest_run(self):
        with open(os.path.join(ROOT, "modules", "telemetry", "base", "rules.json"), encoding="utf-8") as f:
            rule, = [r for g in json.load(f)["groups"] for r in g["rules"] if r.get("alert") == "IdentityBackupOverdue"]
        allowed = int(re.search(r"> (\d+) or", rule["expr"]).group(1))
        self.assertGreater(allowed, 86400 + self.job["activeDeadlineSeconds"])
        self.assertLess(allowed, 2 * 86400)
        self.assertIn(f"more than {allowed // 3600} hours old", rule["annotations"]["description"])

    def test_the_pod_has_no_token_and_no_privileges(self):
        self.assertIs(self.pod["automountServiceAccountToken"], False)
        self.assertNotIn("serviceAccountName", self.pod)
        self.assertEqual(self.pod["securityContext"], {
            "fsGroup": 102, "runAsGroup": 102, "runAsNonRoot": True, "runAsUser": 26,
            "seccompProfile": {"type": "RuntimeDefault"}})
        self.assertEqual(self.container["securityContext"], {
            "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}, "readOnlyRootFilesystem": True})

    def test_the_job_and_the_reader_run_the_database_s_image(self):
        image = rendered.find(self.docs, "Cluster", "keycloak-db", "keycloak")["spec"]["imageName"]
        self.assertIn("@sha256:", image)
        self.assertEqual(self.container["image"], image)
        self.assertIn(f"image: {image}\n", self.reader)

    def test_it_keeps_several_dumps_and_reads_the_operator_s_credentials(self):
        env = {e["name"]: e.get("value", e.get("valueFrom")) for e in self.container["env"]}
        self.assertGreaterEqual(int(env["BACKUP_KEEP"]), 2)
        self.assertEqual(env["PGPASSWORD"], {"secretKeyRef": {"name": "keycloak-db-app", "key": "password"}})
        self.assertEqual((env["BACKUP_PRIMARY"], env["BACKUP_SOURCE"]), ("keycloak-db-rw", "keycloak-db-r"))
        with open(SCRIPT, encoding="utf-8") as f:
            used = set(re.findall(r"\$((?:BACKUP|PG)[A-Z_]+)", f.read()))
        self.assertLessEqual(used, set(env))

    def test_the_script_is_mounted_and_the_dumps_have_a_volume_of_their_own(self):
        volumes = {v["name"]: v for v in self.pod["volumes"]}
        script = rendered.find(self.docs, "ConfigMap", "keycloak-backup", "keycloak")
        self.assertEqual(volumes["script"]["configMap"], {"name": script["metadata"]["name"]})
        self.assertEqual(list(script["data"]), ["backup.sh"])
        self.assertEqual(self.container["command"], ["bash", "/scripts/backup.sh"])
        self.assertIn("sizeLimit", volumes["work"]["emptyDir"])
        self.assertEqual(volumes["backups"]["persistentVolumeClaim"], {"claimName": "keycloak-backup"})
        claim = rendered.find(self.docs, "PersistentVolumeClaim", "keycloak-backup", "keycloak")
        self.assertEqual(claim["metadata"]["annotations"], {"kustomize.toolkit.fluxcd.io/prune": "disabled"})
        users = [d["metadata"]["name"] for d in self.docs if d["kind"] != "PersistentVolumeClaim"
                 and "'claimName': 'keycloak-backup'" in str(d)]
        self.assertEqual(users, ["keycloak-backup", "keycloak-backup-copy"])
        self.assertIn("mountPath: /backups, readOnly: true", self.reader)
        self.assertIn("{name: BACKUP_WORK, value: /work}", self.reader)
        self.assertIn("{name: work, mountPath: /work}", self.reader)
        self.assertRegex(self.reader, r"- name: work\n +emptyDir:\n +sizeLimit:")

    def test_only_the_database_admits_it_and_nothing_reaches_it(self):
        # What it reaches is checked with every other workload's in network_egress_test.py.
        self.assertEqual(self.job["template"]["metadata"]["labels"], LABELS)
        own = self.policy("keycloak-backup")
        self.assertEqual((own["podSelector"], own["policyTypes"]), ({"matchLabels": LABELS}, ["Ingress", "Egress"]))
        self.assertFalse(own.get("ingress"))
        admitted = [r for r in self.policy("keycloak-db")["ingress"] if {"podSelector": {"matchLabels": LABELS}} in r["from"]]
        self.assertEqual([r["ports"] for r in admitted], [[{"port": 5432}]])
        self.assertNotIn("keycloak-backup", str(self.policy("keycloak")))


if __name__ == "__main__":
    unittest.main()
