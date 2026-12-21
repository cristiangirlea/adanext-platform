"""The identity module's copies outside the cluster: the job as rendered, and its script with the real
openssl and stand-ins for the database and the destination. tests/backup_copy.py in the module runs
the same script in the job's own images."""
import hashlib
import json
import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402
from support import ROOT, find_bash, run  # noqa: E402

IDENTITY = os.path.join(ROOT, "modules", "identity")
SCRIPT = os.path.join(IDENTITY, "base", "backup-copy.sh")
LABELS = {"app": "keycloak-backup-copy"}
NAME = "keycloak-20260110T021700Z.dump"
STUBS = {
    "psql": 'sql=$(cat)\necho "$* $sql" >> "$STATE/sql"\ncase "$FAKE $sql" in\n  nodb*) exit 2 ;;\n  lost*) ;;\n'
            "  *UPDATE*) echo recorded ;;\nesac",
    # The destination is the folder STATE/there; like the real tool, it skips a name that exists and ends
    # with status 3 for a folder that is not there.
    "rclone": 'echo "$*" >> "$STATE/rclone"\ndo=$1\nfor last; do :; done\nto="$STATE/there/$(basename "$last")"\n'
              'while [ "$#" -gt 1 ]; do\n  [ "$1" = --include ] && include=$2\n  shift\ndone\ncase "$FAKE $do" in\n'
              '  "refused copyto") exit 1 ;;\n  "cut copyto") mkdir -p "$STATE/there"; echo short > "$to" ;;\n'
              '  *copyto) mkdir -p "$STATE/there"; [ -e "$to" ] || cp "$COPY_SEALED"/keycloak-*.cms "$to" ;;\n'
              '  "unread lsf") exit 1 ;;\n  *lsf)\n    cd "$STATE/there" 2>/dev/null || exit 3\n'
              '    for f in $include; do [ ! -f "$f" ] || echo "$(stat -c %s "$f");$f"; done ;;\nesac',
}


class ScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = cls.enterClassContext(tempfile.TemporaryDirectory())
        for name, kind in (("good", "rsa:3072"), ("weak", "rsa:2048")):
            r = run([find_bash(), "-c", 'openssl req -x509 -newkey "$2" -keyout "$1.key" -out "$1.pem" -days 1 -noenc -subj /CN=t',
                     "keys", name, kind], cwd=cls.keys, env={"MSYS_NO_PATHCONV": "1"})
            if r.returncode:
                raise AssertionError(r.stderr)

    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory()).replace("\\", "/")
        for folder in ("bin", "state", "backups", "sealed", "config"):
            os.makedirs(os.path.join(self.root, folder))
        for name, body in STUBS.items():
            path = os.path.join(self.root, "bin", name)
            self.write(f"bin/{name}", "#!/usr/bin/env bash\n" + body + "\n")
            os.chmod(path, 0o755)
        self.secret()

    def write(self, name, text):
        with open(os.path.join(self.root, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def read(self, *names):
        with open(os.path.join(*names), encoding="utf-8") as f:
            return f.read()

    def secret(self, **changes):
        keys = {"recipient.pem": self.read(self.keys, "good.pem"), "destination": "offsite:bucket/folder\n",
                "rclone.conf": "[offsite]\n", **changes}
        for name, text in keys.items():
            path = os.path.join(self.root, "config", name)
            if text is not None:
                self.write("config/" + name, text)
            elif os.path.exists(path):
                os.remove(path)

    def dump(self, name=NAME, text="users", total=None):
        self.write("backups/" + name, text)
        self.write(f"backups/{name}.sha256", f"{total or hashlib.sha256(text.encode()).hexdigest()}  {name}\n")

    def step(self, *steps, fake=""):
        text = ""
        for step in steps:
            r = run([find_bash(), "-c", 'PATH="$(cd "$1/bin" && pwd):$PATH"; exec sh "$2" "$3"', "copy", self.root,
                     SCRIPT.replace("\\", "/"), step], cwd=self.root,
                    env={"STATE": self.root + "/state", "FAKE": fake, "COPY_CONFIG": self.root + "/config",
                         "COPY_BACKUPS": self.root + "/backups", "COPY_SEALED": self.root + "/sealed",
                         "PGHOST": "primary", "PGDATABASE": "keycloak"})
            text += r.stdout + r.stderr
            if r.returncode:
                return r.returncode, text
        return 0, text

    def there(self):
        folder = os.path.join(self.root, "state", "there")
        return sorted(os.listdir(folder)) if os.path.exists(folder) else []

    def test_the_newest_dump_leaves_encrypted_and_its_time_is_recorded(self):
        self.dump("keycloak-20260109T021700Z.dump", "older")
        self.dump()
        self.write("backups/keycloak-20270101T000000Z.dump.damaged", "aside")
        code, text = self.step("want", "seal", "copy", "record")
        self.assertEqual(code, 0, text)
        name, = self.there()
        self.assertRegex(name, "^" + re.escape(NAME) + r"\.[0-9a-f]{16}\.[0-9a-f]{16}\.cms$")
        self.assertIn(hashlib.sha256(b"users").hexdigest(), text)
        opened = run([find_bash(), "-c", 'openssl cms -decrypt -binary -inform DER -in "$1" -inkey "$2"', "open",
                      f"{self.root}/state/there/{name}", self.keys.replace("\\", "/") + "/good.key"], cwd=self.root)
        self.assertEqual((opened.returncode, opened.stdout), (0, "users"))
        sql = self.read(self.root, "state", "sql")
        self.assertLess(sql.index("INSERT INTO platform_copy.status"), sql.index("UPDATE platform_copy.status"))
        self.assertIn("at=2026-01-10T02:17:00Z", sql)
        self.assertIn(f"offsite:bucket/folder/{name}", self.read(self.root, "state", "rclone"))

    def test_without_the_secret_nothing_runs(self):
        self.dump()
        self.secret(**{"recipient.pem": None, "destination": None, "rclone.conf": None})
        code, text = self.step("want", "seal", "copy", "record")
        self.assertEqual((code, text), (0, "copy: no Secret keycloak-backup-copy, so no copy is made\n"))
        self.assertEqual(self.there() + os.listdir(os.path.join(self.root, "sealed")), [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "state", "sql")))

    def test_the_dump_the_backup_named_last_goes_out_even_if_the_clock_went_back(self):
        self.dump("keycloak-20270101T000000Z.dump", "from a wrong clock")
        self.dump()
        self.write("backups/latest", NAME + "\n")
        self.assertEqual(self.step("seal", "copy")[0], 0)
        self.assertTrue(self.there()[0].startswith(NAME))
        for text, message in (("../x\n", "name is not one"), ("", "name is not one"),
                              ("keycloak-20260111T021700Z.dump\n", "is not a file")):
            self.write("backups/latest", text)
            code, said = self.step("seal")
            self.assertEqual(code, 1)
            self.assertIn(message, said)

    def test_a_certificate_replaced_during_the_run_changes_nothing(self):
        self.dump()
        # The Secret changes right after the fingerprint was taken.
        real = run([find_bash(), "-c", "command -v openssl"], cwd=self.root).stdout.strip()
        self.write("bin/openssl", f'#!/usr/bin/env bash\n"{real}" "$@"\ncode=$?\n'
                                  'case "$*" in *"-outform DER"*) echo other > "$COPY_CONFIG/recipient.pem" ;; esac\nexit $code\n')
        os.chmod(os.path.join(self.root, "bin", "openssl"), 0o755)
        self.assertEqual(self.step("seal")[0], 0)
        self.assertEqual(self.read(self.root, "config", "recipient.pem"), "other\n")
        name, = [n for n in os.listdir(os.path.join(self.root, "sealed")) if n.endswith(".cms")]
        opened = run([find_bash(), "-c", 'openssl cms -decrypt -binary -inform DER -in "$1" -inkey "$2"', "open",
                      f"{self.root}/sealed/{name}", self.keys.replace("\\", "/") + "/good.key"], cwd=self.root)
        self.assertEqual((opened.returncode, opened.stdout), (0, "users"))

    def test_an_empty_or_lone_key_is_no_missing_secret(self):
        self.dump()
        nothing = {"recipient.pem": None, "destination": None, "rclone.conf": None}
        for keys in ({"rclone.conf": "[offsite]\n"}, {"rclone.conf": ""}, {"destination": ""}, {"recipient.pem": ""},
                     {"recipient.pem": "", "destination": "", "rclone.conf": ""}):
            with self.subTest(keys=list(keys)):
                self.secret(**{**nothing, **keys})
                code, text = self.step("want", "seal", "copy", "record")
                self.assertEqual(code, 1, text)
                self.assertIn("lacks one of", text)
        self.assertEqual(self.there(), [])

    def test_a_secret_that_disappears_after_sealing_is_no_copy(self):
        self.dump()
        self.assertEqual(self.step("want", "seal")[0], 0)
        self.secret(**{"recipient.pem": None, "destination": None, "rclone.conf": None})
        code, text = self.step("copy")
        self.assertEqual((code, self.there()), (1, []))
        self.assertIn("was not copied", text)

    def test_misspelled_keys_are_no_missing_secret(self):
        self.dump()
        self.secret(**{"recipient.pem": None, "destination": None, "rclone.conf": None, "rclone.cfg": "[offsite]\n"})
        code, text = self.step("want", "seal", "copy")
        self.assertEqual(code, 1)
        self.assertIn("holds rclone.cfg, which", text)

    def test_a_private_key_beside_the_three_keys_stops_the_upload(self):
        self.dump()
        self.secret(**{"backup-key.pem": self.read(self.keys, "good.key")})
        code, text = self.step("want", "seal", "copy", "record")
        self.assertEqual((code, self.there()), (1, []))
        self.assertIn("holds backup-key.pem, which", text)
        self.assertNotIn("PRIVATE KEY", text)
        self.assertNotIn("UPDATE", self.read(self.root, "state", "sql"))

    def test_a_dump_that_changes_after_its_sum_was_taken_does_not_leave(self):
        self.dump()
        real = run([find_bash(), "-c", "command -v openssl"], cwd=self.root).stdout.strip()
        self.write("bin/openssl", f'#!/usr/bin/env bash\ncase "$*" in *-encrypt*) echo cut > "$COPY_BACKUPS/{NAME}" ;; esac\n'
                                  f'exec "{real}" "$@"\n')
        os.chmod(os.path.join(self.root, "bin", "openssl"), 0o755)
        code, text = self.step("seal")
        self.assertEqual(code, 1)
        self.assertIn("changed while it was encrypted", text)
        self.assertEqual([n for n in os.listdir(os.path.join(self.root, "sealed")) if n.endswith(".cms")], [])

    def test_a_hidden_key_is_one_and_the_volume_s_own_files_are_not(self):
        self.dump()
        self.secret(**{"recipient.pem": None, "destination": None, "rclone.conf": None, "..data": "mounted"})
        self.assertEqual(self.step("want", "seal", "copy")[0], 0)
        self.write("config/.rclone.conf", "[offsite]\n")
        code, text = self.step("want", "seal", "copy")
        self.assertEqual(code, 1)
        self.assertIn("holds .rclone.conf, which", text)

    def test_half_a_secret_is_wanted_and_fails(self):
        self.dump()
        for missing in ("recipient.pem", "destination", "rclone.conf"):
            with self.subTest(missing=missing):
                self.secret(**{missing: None})
                self.write("state/sql", "")
                self.assertEqual(self.step("want")[0], 0)
                self.assertIn("INSERT", self.read(self.root, "state", "sql"))
                code, text = self.step("seal", "copy")
                self.assertEqual(code, 1, text)
                self.assertIn("lacks one of", text)
                for name in os.listdir(os.path.join(self.root, "sealed")):
                    os.remove(os.path.join(self.root, "sealed", name))

    def test_nothing_is_sealed_for_an_unusable_certificate_or_from_a_bad_dump(self):
        self.dump()
        key = self.read(self.keys, "good.key")
        for recipient, message in ((self.read(self.keys, "weak.pem"), "3072 bits"), ("text\n", "3072 bits"),
                                   (self.read(self.keys, "good.pem") + key, "holds a private key")):
            with self.subTest(message=message):
                self.secret(**{"recipient.pem": recipient})
                code, text = self.step("seal")
                self.assertEqual(code, 1, text)
                self.assertIn(message, text)
        self.secret()
        self.dump(total="0" * 64)
        code, text = self.step("seal")
        self.assertEqual(code, 1)
        self.assertIn(f"{NAME} fails its checksum", text)
        for name in (NAME, NAME + ".sha256"):
            os.remove(os.path.join(self.root, "backups", name))
        code, text = self.step("seal")
        self.assertEqual(code, 1)
        self.assertIn("no verified backup yet", text)
        self.assertEqual([n for n in os.listdir(os.path.join(self.root, "sealed")) if n.endswith(".cms")], [])

    def test_only_a_whole_copy_at_a_named_destination_counts(self):
        self.dump()
        self.assertEqual(self.step("seal")[0], 0)
        for destination in ("/tmp/x", ":local:/tmp", "offsite:", "-x:y"):
            with self.subTest(destination=destination):
                self.secret(destination=destination)
                code, text = self.step("copy")
                self.assertEqual(code, 1)
                self.assertIn("destination must be", text)
        self.secret()
        for fake, message in {"refused": "cannot copy", "unread": "cannot read the destination", "cut": "is not the whole copy"}.items():
            with self.subTest(fake=fake):
                code, text = self.step("copy", fake=fake)
                self.assertEqual(code, 1)
                self.assertIn(message, text)
        # The cut one stays and is not mistaken for a copy; the next run sends a whole one beside it.
        cut, = self.there()
        for path in os.listdir(os.path.join(self.root, "sealed")):
            os.remove(os.path.join(self.root, "sealed", path))
        self.assertEqual(self.step("seal", "copy")[0], 0)
        self.assertEqual(len(self.there()), 2)
        self.assertEqual(self.read(self.root, "state", "there", cut), "short\n")
        # A whole one is enough: a later run adds nothing.
        for path in os.listdir(os.path.join(self.root, "sealed")):
            os.remove(os.path.join(self.root, "sealed", path))
        self.assertEqual(self.step("seal", "copy")[0], 0)
        self.assertEqual(len(self.there()), 2)

    def test_a_time_the_primary_did_not_take_fails_the_run(self):
        self.dump()
        self.assertEqual(self.step("want", fake="nodb")[0], 1)
        self.assertEqual(self.step("seal")[0], 0)
        for fake in ("nodb", "lost"):
            code, text = self.step("record", fake=fake)
            self.assertEqual(code, 1)
            self.assertIn("did not record it", text)

    def test_flux_changes_nothing_in_the_script(self):
        text = self.read(SCRIPT)
        self.assertNotIn("${", text)
        self.assertNotIn("$$", text)


class ManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = rendered.render(os.path.join(IDENTITY, "profiles", "local"))
        cls.cron = rendered.find(cls.docs, "CronJob", "keycloak-backup-copy", "keycloak")["spec"]
        cls.job = cls.cron["jobTemplate"]["spec"]
        cls.pod = cls.job["template"]["spec"]
        cls.steps = {c["name"]: c for c in cls.pod["initContainers"] + cls.pod["containers"]}

    def test_the_steps_run_in_order_and_do_not_overlap(self):
        # The one that records starts only after all init containers ended well.
        self.assertEqual([c["name"] for c in self.pod["initContainers"]], ["want", "seal", "copy"])
        self.assertEqual([c["name"] for c in self.pod["containers"]], ["record"])
        for name, step in self.steps.items():
            self.assertEqual(step["command"], ["sh", "/scripts/backup-copy.sh", name])
        self.assertEqual(self.cron["concurrencyPolicy"], "Forbid")
        self.assertEqual(self.pod["restartPolicy"], "Never")

    def test_no_step_holds_more_than_its_part(self):
        secrets = {v["name"]: v["secret"] for v in self.pod["volumes"] if "secret" in v}
        self.assertEqual({n: [i["key"] for i in s["items"]] if "items" in s else None for n, s in secrets.items()},
                         {"recipient": ["recipient.pem", "destination"], "destination": None})
        self.assertTrue(all(s["optional"] is True and s["secretName"] == "keycloak-backup-copy" for s in secrets.values()))
        mounts = {n: {m["name"]: m.get("readOnly", False) for m in s["volumeMounts"]} for n, s in self.steps.items()}
        self.assertEqual(mounts, {
            "want": {"recipient": True, "script": True},
            "seal": {"recipient": True, "backups": True, "sealed": False, "script": True},
            "copy": {"destination": True, "sealed": True, "script": True},
            "record": {"sealed": True, "script": True}})
        password = {n for n, s in self.steps.items() if "PGPASSWORD" in str(s["env"])}
        self.assertEqual(password, {"want", "record"})

    def test_the_pod_has_no_token_and_no_privileges(self):
        self.assertIs(self.pod["automountServiceAccountToken"], False)
        self.assertEqual(self.pod["securityContext"], {
            "fsGroup": 102, "runAsGroup": 102, "runAsNonRoot": True, "runAsUser": 26,
            "seccompProfile": {"type": "RuntimeDefault"}})
        for step in self.steps.values():
            self.assertEqual(step["securityContext"], {
                "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}, "readOnlyRootFilesystem": True})
            self.assertIn("memory", step["resources"]["limits"])

    def test_the_images_are_the_database_s_and_a_pinned_one(self):
        image = rendered.find(self.docs, "Cluster", "keycloak-db", "keycloak")["spec"]["imageName"]
        self.assertEqual({n: s["image"] for n, s in self.steps.items() if n != "copy"},
                         {"want": image, "seal": image, "record": image})
        self.assertRegex(self.steps["copy"]["image"], r"^rclone/rclone:[0-9.]+@sha256:[0-9a-f]{64}$")

    def test_the_backup_job_keeps_no_way_out_and_nothing_reaches_the_copy(self):
        # What each reaches is checked with every other workload's in network_egress_test.py.
        self.assertEqual(self.job["template"]["metadata"]["labels"], LABELS)
        own = rendered.find(self.docs, "NetworkPolicy", "keycloak-backup-copy", "keycloak")["spec"]
        self.assertEqual((own["podSelector"], own["policyTypes"]), ({"matchLabels": LABELS}, ["Ingress", "Egress"]))
        self.assertFalse(own.get("ingress"))
        backup = rendered.find(self.docs, "NetworkPolicy", "keycloak-backup", "keycloak")["spec"]
        self.assertNotIn("ipBlock", str(backup))

    def test_the_alert_allows_a_day_the_gap_and_the_longest_run(self):
        def minutes(cron):
            minute, hour = rendered.find(self.docs, "CronJob", cron, "keycloak")["spec"]["schedule"].split()[:2]
            return int(hour) * 60 + int(minute)
        with open(os.path.join(ROOT, "modules", "telemetry", "base", "rules.json"), encoding="utf-8") as f:
            rule, = [r for g in json.load(f)["groups"] for r in g["rules"] if r.get("alert") == "IdentityBackupCopyOverdue"]
        allowed = int(re.search(r"> (\d+) or", rule["expr"]).group(1))
        gap = (minutes("keycloak-backup-copy") - minutes("keycloak-backup")) * 60
        backup = rendered.find(self.docs, "CronJob", "keycloak-backup", "keycloak")["spec"]["jobTemplate"]["spec"]
        self.assertGreater(gap, backup["activeDeadlineSeconds"])
        self.assertGreater(allowed, 86400 + gap + self.job["activeDeadlineSeconds"])
        self.assertLess(allowed, 2 * 86400)
        self.assertIn(f"more than {allowed // 3600} hours old", rule["annotations"]["description"])


if __name__ == "__main__":
    unittest.main()
