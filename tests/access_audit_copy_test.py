"""The audit records' copies outside the cluster (modules/access/base/audit_copy.py, audit-upload.sh) and
their jobs as rendered: no record is skipped, a changed one shows, and nothing leaves readable."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402
from support import find_bash, run  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "modules" / "access" / "base"
_SPEC = importlib.util.spec_from_file_location("audit_copy", BASE / "audit_copy.py")
copy = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(copy)
trail = copy.trail
CALL = {"company": "north", "subject": "u1", "server": "inventory", "tool": "lookup", "decision": "allowed"}


class CopyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        for name, kind in (("good", "rsa:3072"), ("other", "rsa:3072"), ("weak", "rsa:2048")):
            subprocess.run(["openssl", "req", "-x509", "-newkey", kind, "-keyout", f"{name}.key", "-out", f"{name}.pem",
                            "-days", "1", "-noenc", "-subj", "/CN=t"], cwd=cls.keys, check=True, capture_output=True)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.audit, self.config, self.sealed, self.away = (root / n for n in ("audit", "config", "sealed", "away"))
        self.state = self.audit / "copied"
        for folder in (self.audit, self.state, self.config, self.sealed, self.away):
            folder.mkdir()
        self.root, self.at, self.clock, self.said = root, datetime(2026, 1, 30, 12, tzinfo=timezone.utc), 1000, ""
        self.secret()

    def secret(self, recipient=None, destination="offsite:x"):
        (self.config / "recipient.pem").write_bytes(recipient or (self.keys / "good.pem").read_bytes())
        (self.config / "destination").write_bytes(destination.encode())

    def calls(self, count, days=0, keep=180, **more):
        """That many calls in one life of the service, which continues the trail it finds."""
        self.at += timedelta(days=days)
        t = trail.Trail(self.audit, keep, lambda **e: None, now=lambda: self.at, wait=20)
        try:
            for _ in range(count):
                t.write(**CALL | more)
        finally:
            t.close()

    def job(self, upload=True, meanwhile=lambda: None):
        """One run: what was sealed goes to `away`, unless the upload fails."""
        for path in self.sealed.iterdir():
            path.unlink()
        out, env = io.StringIO(), {"COPY_AUDIT": self.audit, "COPY_STATE": self.state, "COPY_CONFIG": self.config,
                                   "COPY_SEALED": self.sealed}
        env = {k: str(v) for k, v in env.items()}
        with redirect_stdout(out), redirect_stderr(out), mock.patch.object(copy.time, "time", lambda: self.clock):
            code = copy.main(["seal"], env)
            made = sorted(p.name for p in self.sealed.glob("*.cms"))
            if code == 0 and upload:
                for name in made:
                    if not (self.away / name).exists():
                        shutil.copy(self.sealed / name, self.away)
                meanwhile()
                code = copy.main(["record"], env)
        self.said = out.getvalue()
        return code, made

    def known(self):
        return json.loads((self.state / copy.STATE).read_bytes())

    def last(self):
        return max(self.known()["days"].values())[0]

    def opened(self, key="good", first=1):
        """Status, the joined trail's records and what the command said."""
        out = self.root / "opened"
        shutil.rmtree(out, ignore_errors=True)
        said = io.StringIO()
        with redirect_stderr(said):
            code = copy.main(["open", "--key", str(self.keys / f"{key}.key"), "--out", str(out), "--first", str(first), str(self.away)])
        rows = [json.loads(line) for p in trail.files(out) for line in p.read_bytes().splitlines()] if out.exists() else []
        return code, rows, said.getvalue()

    def whole(self, first=1):
        code, rows, said = self.opened(first=first)
        self.assertEqual((code, said), (0, ""))
        self.assertEqual(trail.export(self.root / "opened"), trail.export(self.audit))
        return [r["number"] for r in rows]

    def test_each_run_copies_only_what_is_new_across_days(self):
        self.calls(3)
        self.assertEqual(len(self.job()[1]), 1)
        self.assertEqual(self.known()["caught_up"], 1000)
        self.clock = 2000
        self.assertEqual(self.job(), (0, []))
        self.assertEqual(self.known()["caught_up"], 2000)
        self.calls(2)
        self.calls(4, days=1)
        self.calls(1, days=3)
        code, made = self.job()
        self.assertEqual((code, len(made)), (0, 3))
        self.assertEqual(self.whole(), list(range(1, 11)))
        for path in self.away.iterdir():
            self.assertNotIn(b"inventory", path.read_bytes())
        self.assertNotIn("inventory", self.said)

    def test_a_failed_upload_skips_nothing(self):
        self.calls(2)
        self.job(upload=False)
        self.assertIsNone(self.known()["caught_up"])
        self.assertEqual(self.known()["asked"], 1000)
        self.calls(2)
        self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.whole(), [1, 2, 3, 4])
        # Some copies of the failed run did arrive: they overlap and are no surprise.
        self.calls(1)
        self.job(upload=False)
        shutil.copy(next(self.sealed.glob("*.cms")), self.away)
        self.calls(1)
        self.job()
        self.assertEqual(self.whole(), [1, 2, 3, 4, 5, 6])

    def rewrite(self, file, previous=None, **changes):
        """Someone writes a day again with a sound chain of its own. The hash it ends with."""
        lines = []
        for line in file.read_bytes().splitlines():
            row = json.loads(line) | changes
            row["previous"] = previous or row["previous"]
            lines.append(json.dumps(row).encode() + b"\n")
            previous = trail.hashlib.sha256(lines[-1]).hexdigest()
        file.write_bytes(b"".join(lines))
        return previous

    def test_an_unconfirmed_record_written_anew_at_the_same_length_is_copied(self):
        self.calls(2)
        file, = trail.files(self.audit)
        good = file.read_bytes()
        # The flush of a third record failed after the job could read it; the next try wrote another one.
        self.calls(1, subject="u2")
        self.assertEqual(self.job()[0], 0)
        file.write_bytes(good)
        self.calls(1, subject="u3")
        code, made = self.job()
        self.assertEqual((code, len(made)), (0, 1))
        self.calls(2, days=1)
        self.assertEqual(self.job()[0], 0)
        code, rows, said = self.opened()
        self.assertEqual((code, [r["number"] for r in rows], rows[2]["subject"]), (1, [1, 2, 3, 4, 5], "u3"))
        self.assertEqual(said.count("differ from the joined ones"), 1)

    def test_days_rebuilt_before_the_newest_one_are_copied_again(self):
        for days in (0, 1, 1):
            self.calls(2, days=days)
        self.job()
        first, second, third = trail.files(self.audit)
        sizes = [f.stat().st_size for f in (first, second, third)]
        self.rewrite(third, self.rewrite(second, subject="u9"))
        self.assertEqual([f.stat().st_size for f in (first, second, third)], sizes)
        held = sorted(self.away.iterdir())
        code, made = self.job()
        self.assertEqual((code, len(made)), (0, 2))
        self.calls(1, days=1)
        self.assertEqual(self.job()[0], 0)
        self.assertLess(set(held), set(self.away.iterdir()))
        code, rows, said = self.opened()
        self.assertEqual((code, [r["number"] for r in rows]), (1, list(range(1, 8))))
        self.assertEqual({r["subject"] for r in rows if r["number"] in (3, 4)}, {"u9"})
        self.assertEqual(said.count("differ from the joined ones"), 2)
        # A day that changed while the one after it did not is a broken chain, not a new version.
        self.rewrite(second, subject="u8")
        self.assertEqual(self.job()[0], 1)
        self.assertIn("does not follow the record before it", self.said)
        self.assertEqual(self.last(), 7)

    def test_a_changed_state_never_counts_records_that_were_not_copied(self):
        self.calls(2)
        self.calls(2, days=1)
        self.job()
        self.calls(2)
        good = self.known()
        newest = max(good["days"])
        for change in ({"number": 6}, {"number": 3}, {"number": 99}, {"hash": "0" * 64}, {"day": "2027-01-01"}):
            days = dict(good["days"])
            number, digest = days.pop(newest)
            days[change.get("day", newest)] = [change.get("number", number), change.get("hash", digest)]
            (self.state / copy.STATE).write_text(json.dumps(good | {"days": days}), encoding="utf-8")
            self.clock += 1000
            code, made = self.job(upload=False)
            with self.subTest(change=change):
                if "day" in change:
                    self.assertEqual((code, made), (1, []))
                    self.assertIn("not on the volume any more", self.said)
                else:
                    self.assertEqual((code, len(made)), (0, 1))
                    self.assertRegex(made[0], r"\.000000000003-000000000006\.")

    def test_a_wrong_number_for_an_older_day_is_corrected(self):
        for days in (0, 1, 1):
            self.calls(2, days=days)
        self.job()
        state = self.known()
        state["days"][min(state["days"])][0] = 99
        (self.state / copy.STATE).write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.job()[0], 0)
        self.assertIn("up to 6\n", self.said)
        self.assertEqual([number for number, _ in self.known()["days"].values()], [2, 4, 6])

    def test_a_day_that_disappears_while_an_earlier_one_goes_out_again_still_shows(self):
        self.calls(6)
        self.calls(2, days=1)
        self.job()
        first, second = trail.files(self.audit)
        self.rewrite(second, self.rewrite(first, subject="u9"))
        held = second.read_bytes()
        with mock.patch.object(copy, "RUN", first.stat().st_size // 2):
            self.clock = 2000
            self.assertEqual(self.job()[0], 0)
            self.assertIn("up to 3\n", self.said)
            second.unlink()
            self.assertEqual(self.job(), (1, []))
            self.assertIn("not on the volume any more", self.said)
            self.assertEqual(self.known()["caught_up"], 1000)
            second.write_bytes(held)
            for _ in range(3):
                self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.known()["caught_up"], 2000)
        self.assertEqual([r["subject"] for r in self.opened()[1]], ["u9"] * 6 + ["u1"] * 2)

    def test_a_day_that_no_longer_follows_a_rewritten_one_stops_the_job(self):
        for days in (0, 1, 1):
            self.calls(6, days=days)
        self.job()
        first = trail.files(self.audit)[0]
        self.rewrite(first, subject="u9")
        self.clock = 2000
        with mock.patch.object(copy, "RUN", first.stat().st_size // 2 + 10):
            self.assertEqual(self.job()[0], 0)
            self.assertIn("up to 3\n", self.said)
            for _ in range(2):
                self.assertEqual(self.job()[0], 1)
                self.assertIn("does not follow the record before it", self.said)
        self.assertEqual(self.known()["caught_up"], 1000)

    def test_a_run_says_how_far_it_came_when_the_next_day_has_no_room(self):
        self.calls(6)
        self.calls(2, days=1)
        self.job()
        first, second = trail.files(self.audit)
        self.rewrite(second, self.rewrite(first, subject="u9"))
        with mock.patch.object(copy, "RUN", first.stat().st_size):
            for reached in (6, 8):
                self.assertEqual(self.job()[0], 0)
                self.assertIn(f"up to record {reached},", self.said)
                self.assertIn(f"up to {reached}\n", self.said)

    def test_a_run_that_ends_late_does_not_take_the_state_back(self):
        self.calls(2)
        other = {}

        def meanwhile():
            # Another run seals, uploads and records two more records in between.
            held = [(p.name, p.read_bytes()) for p in self.sealed.iterdir()]
            self.calls(2)
            other["code"] = self.job()[0]
            for path in self.sealed.iterdir():
                path.unlink()
            for name, data in held:
                (self.sealed / name).write_bytes(data)
        self.assertEqual(self.job(meanwhile=meanwhile)[0], 0)
        self.assertEqual(other["code"], 0)
        self.assertIn("another run finished meanwhile", self.said)
        self.assertEqual(self.last(), 4)
        self.assertEqual(self.whole(), [1, 2, 3, 4])
        self.assertEqual([p.name for p in self.state.iterdir()], [copy.STATE])

    def test_a_copy_cut_short_stays_and_a_whole_one_joins_it(self):
        self.calls(2)
        _, (name,) = self.job(upload=False)
        (self.away / name).write_bytes((self.sealed / name).read_bytes()[:300])
        self.calls(1, days=1)
        self.assertEqual(self.job()[0], 0)
        code, rows, said = self.opened()
        self.assertEqual((code, len(rows)), (1, 3))
        self.assertIn(f"{name}: does not open", said)

    def test_a_copy_under_a_wrong_name_is_named_and_not_used(self):
        self.calls(2)
        self.job()
        self.calls(2, days=1)
        self.job()
        first, second = sorted(self.away.iterdir())
        for wrong in ("000000000002-000000000002", "000000000001-000000000009"):
            moved = first.rename(self.away / first.name.replace("000000000001-000000000002", wrong))
            code, _, said = self.opened()
            self.assertEqual(code, 1)
            self.assertIn(f"{moved.name}: holds other records than its name says", said)
            moved.rename(first)
        first.rename(self.away / first.name.replace("2026-01-30", "2026-02-30"))
        code, _, said = self.opened()
        self.assertEqual(code, 1)
        self.assertIn("not named like a copy", said)
        for path in self.away.glob("2026-02-30*"):
            path.rename(self.away / path.name.replace("2026-02-30", "2026-03-30"))
        self.assertEqual(self.opened()[0], 1)

    def test_a_certificate_replaced_during_the_run_changes_nothing(self):
        self.calls(2)
        real = copy.certificate

        def swapped(source, path):
            key = real(source, path)
            source.write_text("other", encoding="utf-8")
            return key
        with mock.patch.object(copy, "certificate", swapped):
            self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.whole(), [1, 2])

    def test_an_unfinished_line_waits_for_the_next_run(self):
        self.calls(2)
        file, = trail.files(self.audit)
        with open(file, "ab") as f:
            f.write(b'{"number": 3')
        self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.last(), 2)
        self.calls(1)
        self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.whole(), [1, 2, 3])

    def test_a_long_gap_goes_out_in_pieces_over_several_runs(self):
        self.calls(9)
        size = trail.files(self.audit)[0].stat().st_size // 9
        with mock.patch.object(copy, "PIECE", size * 2 + 10), mock.patch.object(copy, "RUN", size * 4):
            self.assertEqual(len(self.job()[1]), 2)
            # Not every record is copied yet, so the time still says when copying was asked for.
            self.assertIsNone(self.known()["caught_up"])
            for _ in range(2):
                self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.known()["caught_up"], 1000)
        self.assertEqual(self.whole(), list(range(1, 10)))

    def test_no_run_seals_more_than_its_limit(self):
        self.calls(9)
        self.calls(3, days=1)
        sizes = [len(line) for f in trail.files(self.audit) for line in f.read_bytes().splitlines(keepends=True)]
        limit, sent, real = max(sizes) * 5 - 1, [], copy.encrypt
        with mock.patch.object(copy, "PIECE", max(sizes) * 2 - 1), mock.patch.object(copy, "RUN", limit), \
                mock.patch.object(copy, "encrypt", lambda data, *more: (sent.append(len(data)), real(data, *more))):
            while self.job()[0] == 0 and sum(sent):
                self.assertLessEqual(sum(sent), limit)
                sent.clear()
        self.assertEqual(self.known()["caught_up"], 1000)
        self.assertEqual(self.whole(), list(range(1, 13)))

    def test_a_record_changed_after_its_copy_shows(self):
        self.calls(2)
        self.calls(3, days=1)
        self.job()
        saved = {p: p.read_bytes() for p in self.away.iterdir()}
        file = trail.files(self.audit)[-1]
        # Someone writes the newest day again, with a sound chain of its own.
        lines, previous = [], json.loads(file.read_bytes().splitlines()[0])["previous"]
        for line in file.read_bytes().splitlines():
            row = json.loads(line) | {"subject": "other", "previous": previous}
            lines.append(json.dumps(row).encode() + b"\n")
            previous = trail.hashlib.sha256(lines[-1]).hexdigest()
        file.write_bytes(b"".join(lines))
        self.calls(1)
        code, made = self.job()
        self.assertEqual((code, len(made)), (0, 1))
        self.assertIn("changed since it was copied", self.said)
        self.assertEqual({p: p.read_bytes() for p in saved}, saved)
        code, rows, said = self.opened()
        self.assertEqual((code, len(rows)), (1, 6))
        self.assertEqual(said.count("differ from the joined ones"), 1)

    def test_a_damaged_trail_is_not_copied(self):
        self.calls(2)
        self.calls(2, days=1)
        self.job()
        self.clock = 2000
        self.calls(2, days=1)
        for file, at in ((trail.files(self.audit)[-1], 0), (trail.files(self.audit)[-1], 1)):
            good = file.read_bytes()
            lines = good.splitlines(keepends=True)
            lines[at] = lines[at].replace(b'"u1"', b'"u2"') if at == 0 else b""
            file.write_bytes(b"".join(lines) + lines[0] * (at == 1))
            code, made = self.job()
            self.assertEqual((code, made), (1, []))
            self.assertIn("line", self.said)
            self.assertEqual(self.known()["caught_up"], 1000)
            file.write_bytes(good)
        self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.whole(), [1, 2, 3, 4, 5, 6])

    def test_copies_begin_after_expired_days_and_say_what_was_missed(self):
        for _ in range(4):
            self.calls(2, days=1, keep=2)
        self.assertEqual(self.job()[0], 0)
        self.assertEqual(self.last(), 8)
        begin = trail.beginning(self.audit)[1] + 1
        self.assertGreater(begin, 1)
        self.assertIn(f"the first record to copy is {begin}\n", self.said)
        self.assertEqual(self.whole(first=begin), list(range(begin, 9)))
        for _ in range(4):
            self.calls(2, days=1, keep=2)
        self.assertEqual(self.job()[0], 0)
        self.assertIn("records 9 to 10 expired before they were copied", self.said)

    def test_records_that_expire_before_the_first_upload_succeeds_are_named(self):
        for recipient, code in ((None, 0), (b"text", 1)):
            with self.subTest(code=code):
                self.calls(2, keep=2)
                begin = trail.beginning(self.audit)[1] + 1
                self.secret(recipient)
                self.assertEqual(self.job(upload=False)[0], code)
                self.secret()
                for _ in range(3):
                    self.calls(2, days=1, keep=2)
                self.assertEqual(self.job()[0], 0)
                self.assertIn(f"records {begin} to {trail.beginning(self.audit)[1]} expired before they were copied", self.said)
            (self.state / copy.STATE).unlink()

    def test_a_destination_that_differs_by_a_space_is_another_one(self):
        self.calls(2)
        self.secret(destination="offsite:x \n")
        self.job()
        self.secret(destination="offsite:x \n\n")
        self.assertEqual(self.job(), (0, []))
        self.secret(destination="offsite:x\n")
        self.assertEqual(len(self.job()[1]), 1)

    def test_another_destination_or_certificate_gets_every_record(self):
        self.calls(2)
        self.calls(2, days=1)
        self.job()
        for change in ({"destination": "offsite:y"}, {"destination": "offsite:y", "recipient": (self.keys / "other.pem").read_bytes()}):
            for path in self.away.iterdir():
                path.unlink()
            self.secret(**change)
            self.clock += 1000
            # A failed upload there keeps what is known; the next run starts over again.
            self.assertEqual(self.job(upload=False)[0], 0)
            self.assertEqual(self.job()[0], 0)
            self.assertIn("copying every record from 1 on", self.said)
            self.assertEqual(self.known()["caught_up"], self.clock)
            self.assertEqual(self.job(), (0, []))
            code, rows, said = self.opened("other" if "recipient" in change else "good")
            self.assertEqual((code, said, len(rows)), (0, "", 4))

    def test_another_destination_gets_every_record_also_over_several_runs(self):
        self.calls(4)
        self.job()
        for path in self.away.iterdir():
            path.unlink()
        self.secret(destination="offsite:y")
        self.clock = 2000
        file, = trail.files(self.audit)
        with mock.patch.object(copy, "RUN", file.stat().st_size // 2 + 10):
            for number, caught_up in ((2, 1000), (4, 2000)):
                self.assertEqual(self.job()[0], 0)
                self.assertEqual((self.known()["number"], self.known()["caught_up"]), (number, caught_up))
        self.assertEqual(self.whole(), [1, 2, 3, 4])

    def test_without_the_secret_nothing_happens_and_half_of_one_counts_as_asked(self):
        self.calls(1)
        for path in list(self.config.iterdir()):
            path.unlink()
        self.assertEqual(self.job(), (0, []))
        self.assertFalse((self.state / copy.STATE).exists())
        self.secret()
        (self.config / "recipient.pem").unlink()
        self.assertEqual(self.job(), (1, []))
        self.assertIn("lacks one of", self.said)
        self.assertEqual(self.known()["asked"], 1000)

    def test_an_unusable_certificate_or_state_copies_nothing(self):
        self.calls(1)
        for text, message in (((self.keys / "weak.pem").read_bytes(), "3072 bits"), (b"text", "3072 bits"),
                              ((self.keys / "good.pem").read_bytes() + (self.keys / "good.key").read_bytes(), "private key")):
            self.secret(text)
            self.assertEqual(self.job(), (1, []))
            self.assertIn(message, self.said)
        self.secret()
        self.assertEqual(self.job(upload=False)[0], 0)
        good = self.known()
        day = {"2026-01-30": [1, "a" * 64]}
        for change in ({"days": day}, {"target": "a" * 64}, {"number": 1}, {"caught_up": 2}):
            copy.checked(good | change)
        for text in ("{", *(json.dumps(good | change) for change in (
                {"days": {"x": [1, "a" * 64]}}, {"days": {"2026-01-30": [1, "y"]}}, {"days": {"2026-01-30": ["1", "a" * 64]}},
                {"days": []}, {"target": "y"}, {"number": "1"}, {"asked": None}, {"caught_up": "2"}, {"more": 1}))):
            (self.state / copy.STATE).write_text(text, encoding="utf-8")
            self.assertEqual(self.job(), (1, []))
            self.assertIn("state.json is not readable", self.said)

    def test_opening_refuses_another_key_a_changed_copy_and_a_missing_one(self):
        self.calls(2)
        self.job()
        self.calls(2)
        self.job()
        self.calls(2)
        self.job()
        self.assertEqual(self.opened("weak")[0], 1)
        first, second, third = sorted(self.away.iterdir())
        good = second.read_bytes()
        second.write_bytes(good[:-40] + b"x" + good[-39:])
        code, rows, said = self.opened()
        self.assertEqual((code, len(rows)), (1, 2))
        self.assertIn(f"{second.name}: does not open with this key, was cut short or was changed", said)
        second.unlink()
        code, rows, said = self.opened()
        self.assertEqual((code, len(rows)), (1, 2))
        self.assertIn(third.name, said)
        second.write_bytes(good)
        first.unlink()
        code, rows, said = self.opened()
        self.assertEqual((code, [r["number"] for r in rows]), (1, [3, 4, 5, 6]))
        self.assertIn("the copies begin at record 3, not 1", said)
        code, _, said = self.opened(first=5)
        self.assertEqual(code, 1)
        self.assertIn("the copies begin at record 3, before the 5 you expect", said)
        self.assertEqual(self.opened(first=3)[0], 0)
        # The check of the trail alone cannot tell.
        self.assertEqual(trail.export(self.root / "opened"), trail.export(self.audit))


class UploadTest(unittest.TestCase):
    STUB = ('#!/usr/bin/env bash\necho "$*" >> "$STATE/calls"\nfor last; do :; done\nto="$STATE/there/$(basename "$last")"\n'
            'for a; do case "$a" in */sealed/*) from=$a ;; esac; done\ncase "$FAKE $1" in\n  "refused copyto") exit 1 ;;\n'
            '  "cut copyto") echo short > "$to" ;;\n  *copyto) [ -e "$to" ] || cp "$from" "$to" ;;\n  "unread lsf") exit 1 ;;\n'
            '  *lsf) stat -c %s "$to" ;;\nesac\n')

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("bin", "sealed", "config", "state/there"):
            (self.root / name).mkdir(parents=True)
        (self.root / "bin" / "rclone").write_text(self.STUB, encoding="utf-8", newline="\n")
        (self.root / "bin" / "rclone").chmod(0o755)
        self.names = [f"2026-01-30.{n:012}-{n:012}.{'a' * 16}.{'b' * 16}.{'c' * 16}.jsonl.cms" for n in (1, 2)]
        for name in self.names:
            (self.root / "sealed" / name).write_text("sealed " + name, encoding="utf-8")
        (self.root / "sealed" / "pending.json").write_text("{}", encoding="utf-8")
        (self.root / "sealed" / "destination").write_text("offsite:audit\n", encoding="utf-8")
        self.config(conf="[offsite]\n", destination="offsite:audit\n")

    def config(self, **files):
        for name, text in files.items():
            (self.root / "config" / {"conf": "rclone.conf"}.get(name, name)).write_text(text, encoding="utf-8")

    def upload(self, fake=""):
        root = self.root.as_posix()
        r = run([find_bash(), "-c", 'PATH="$(cd "$1/bin" && pwd):$PATH"; exec sh "$2"', "upload", root,
                 (BASE / "audit-upload.sh").as_posix()], cwd=self.root,
                env={"STATE": root + "/state", "FAKE": fake, "COPY_CONFIG": root + "/config", "COPY_SEALED": root + "/sealed",
                     "COPY_REPLICA": "access-1"})
        return r.returncode, r.stdout + r.stderr

    def test_every_copy_arrives_whole_in_its_replica_s_folder(self):
        self.assertEqual(self.upload(), (0, "copy: 2 copies are at the destination\n"))
        self.assertEqual(sorted(p.name for p in (self.root / "state/there").iterdir()), self.names)
        self.assertIn(f"offsite:audit/access-1/2026-01-30/{self.names[0]}", (self.root / "state/calls").read_text(encoding="utf-8"))
        self.assertEqual(self.upload()[0], 0)

    def test_what_did_not_arrive_whole_fails(self):
        for fake, message in {"refused": "cannot copy", "unread": "cannot read", "cut": "is not the whole copy"}.items():
            with self.subTest(fake=fake):
                code, text = self.upload(fake)
                self.assertEqual(code, 1)
                self.assertIn(message, text)
                for path in (self.root / "state/there").iterdir():
                    path.unlink()
        for destination in ("/tmp/x", ":local:/tmp", "offsite:", ""):
            self.config(destination=destination)
            (self.root / "sealed" / "destination").write_text(destination, encoding="utf-8")
            code, text = self.upload()
            self.assertEqual(code, 1)
            self.assertIn("destination must be" if destination else "lacks one of", text)

    def test_nothing_sealed_is_no_failure_unless_copies_were_asked_for(self):
        for name in self.names:
            (self.root / "sealed" / name).unlink()
        self.assertEqual(self.upload(), (0, "copy: no new records\n"))
        (self.root / "sealed" / "pending.json").unlink()
        self.assertEqual(self.upload()[0], 1)
        for keys in ({"destination": ""}, {"conf": ""}, {"conf": "", "destination": ""}):
            self.config(**{"conf": "[offsite]\n", "destination": "offsite:audit\n", **keys})
            code, text = self.upload()
            self.assertEqual(code, 1)
            self.assertIn("lacks one of", text)
        (self.root / "config" / "destination").unlink()
        self.assertEqual(self.upload()[0], 1)
        (self.root / "config" / "rclone.conf").rename(self.root / "config" / "rclone.cfg")
        self.assertIn("holds rclone.cfg, which", self.upload()[1])
        (self.root / "config" / "rclone.cfg").rename(self.root / "config" / ".rclone.conf")
        code, text = self.upload()
        self.assertEqual(code, 1)
        self.assertIn("holds .rclone.conf, which", text)
        (self.root / "config" / ".rclone.conf").rename(self.root / "config" / "..data")
        self.assertEqual(self.upload(), (0, ""))

    def test_a_private_key_or_another_destination_than_the_sealed_one_stops_the_upload(self):
        (self.root / "config" / "audit-key.pem").write_text("-----BEGIN PRIVATE KEY-----", encoding="utf-8")
        code, text = self.upload()
        self.assertEqual(code, 1)
        self.assertIn("holds audit-key.pem, which", text)
        self.assertNotIn("BEGIN", text)
        (self.root / "config" / "audit-key.pem").unlink()
        (self.root / "config" / "destination").write_text("offsite:new", encoding="utf-8")
        code, text = self.upload()
        self.assertEqual(code, 1)
        self.assertIn("the destination changed", text)
        self.assertEqual(list((self.root / "state/there").iterdir()), [])

    def test_a_secret_that_disappears_after_sealing_is_no_copy(self):
        for path in (self.root / "config").iterdir():
            path.unlink()
        code, text = self.upload()
        self.assertEqual(code, 1)
        self.assertIn("nothing was copied", text)
        self.assertEqual(list((self.root / "state/there").iterdir()), [])


class ManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = rendered.render(str(ROOT / "modules" / "access" / "profiles" / "local"))
        cls.crons = [rendered.find(cls.docs, "CronJob", f"access-copy-{n}", "access")["spec"] for n in (0, 1)]
        cls.pod = cls.crons[0]["jobTemplate"]["spec"]["template"]["spec"]
        cls.steps = {c["name"]: c for c in cls.pod["initContainers"] + cls.pod["containers"]}

    def test_each_replica_has_the_same_job_on_its_own_node_and_volume(self):
        replicas = rendered.find(self.docs, "StatefulSet", "access", "access")["spec"]["replicas"]
        self.assertEqual(replicas, len(self.crons))
        one, two = (json.dumps(c) for c in self.crons)
        for name in ("access-0", ):
            self.assertIn(f'"statefulset.kubernetes.io/pod-name": "{name}"', one)
            self.assertIn(f'"claimName": "audit-{name}"', one)
        self.assertEqual(one.replace("access-0", "access-1"), two)
        self.assertEqual(self.crons[0]["concurrencyPolicy"], "Forbid")

    def test_no_step_holds_both_records_and_credentials(self):
        self.assertEqual(list(self.steps), ["seal", "copy", "record"])
        mounts = {n: {(m["name"], m["mountPath"]): m.get("readOnly", False) for m in s["volumeMounts"]}
                  for n, s in self.steps.items()}
        self.assertEqual(mounts, {
            "seal": {("program", "/program"): True, ("recipient", "/recipient"): True, ("audit", "/audit"): True,
                     ("audit", "/state"): False, ("sealed", "/sealed"): False},
            "copy": {("program", "/program"): True, ("destination", "/destination"): True, ("sealed", "/sealed"): True},
            "record": {("program", "/program"): True, ("audit", "/state"): False, ("sealed", "/sealed"): True}})
        for step in self.steps.values():
            for m in step["volumeMounts"]:
                self.assertEqual(m.get("subPath"), "copied" if m["mountPath"] == "/state" else None)
            self.assertEqual(step["securityContext"], {
                "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}, "readOnlyRootFilesystem": True})
            self.assertIn("memory", step["resources"]["limits"])
        secrets = {v["name"]: v["secret"] for v in self.pod["volumes"] if "secret" in v}
        self.assertEqual({n: ([i["key"] for i in s["items"]] if "items" in s else None, s["optional"]) for n, s in secrets.items()},
                         {"recipient": (["recipient.pem", "destination"], True), "destination": (None, True)})
        self.assertIs(self.pod["automountServiceAccountToken"], False)

    def test_the_mounted_programs_are_the_tested_ones(self):
        config, = [d for d in self.docs if d["kind"] == "ConfigMap" and "audit_copy.py" in d["data"]]
        for name in ("audit_copy.py", "audit-upload.sh", "trail.py"):
            self.assertEqual(config["data"][name], (BASE / name).read_text(encoding="utf-8"))
            self.assertNotIn("${", config["data"][name])
            self.assertNotIn("$$", config["data"][name])
        sealed, = [v["emptyDir"]["sizeLimit"] for v in self.pod["volumes"] if v["name"] == "sealed"]
        self.assertEqual(sealed, "512Mi")
        self.assertLess(copy.RUN + copy.PIECE, 512 * 1024 * 1024)
        images = {s["image"] for s in self.steps.values()}
        self.assertTrue(all("@sha256:" in i for i in images), images)
        self.assertIn(rendered.find(self.docs, "StatefulSet", "access", "access")["spec"]["template"]["spec"]
                      ["containers"][0]["image"], images)

    def test_the_service_s_own_policy_and_service_do_not_cover_the_jobs(self):
        labels = self.crons[0]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
        self.assertEqual(labels, {"app": "access-copy"})
        own = rendered.find(self.docs, "NetworkPolicy", "access-copy", "access")["spec"]
        self.assertEqual((own["podSelector"], own["policyTypes"]), ({"matchLabels": labels}, ["Ingress", "Egress"]))
        self.assertFalse(own.get("ingress"))
        self.assertNotIn("ipBlock", str(rendered.find(self.docs, "NetworkPolicy", "access", "access")))


if __name__ == "__main__":
    unittest.main()
