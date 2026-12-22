"""The access module's audit trail (modules/access/base/trail.py): a record is on disk before the
call may go on, nothing unconfirmed is trusted, and a changed trail shows."""
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import threading
import time
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("access_trail", ROOT / "modules" / "access" / "base" / "trail.py")
trail = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(trail)

CALL = {"company": "north", "subject": "u1", "server": "inventory", "tool": "lookup", "decision": "allowed"}


class TrailTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.said, self.at = [], datetime(2026, 1, 30, 12, tzinfo=timezone.utc)

    def open(self, **options):
        made = trail.Trail(self.folder, 2, lambda **e: self.said.append(e), now=lambda: self.at, **options)
        self.addCleanup(made.close)
        return made

    def rows(self):
        return [json.loads(line) for p in trail.files(self.folder) for line in p.read_bytes().splitlines()]

    def test_write_returns_only_after_the_flush(self):
        order, held = [], threading.Event()

        def sync(handle):
            order.append(len(self.rows()))
            held.wait(5)

        t = self.open(sync=sync, wait=5)
        done = threading.Thread(target=lambda: (t.write(**CALL), order.append("returned")))
        done.start()
        time.sleep(0.2)
        self.assertEqual(order, [1])
        held.set()
        done.join(5)
        self.assertEqual(order, [1, "returned"])

    def test_a_slow_disk_refuses(self):
        held = threading.Event()
        self.addCleanup(held.set)
        t = self.open(sync=lambda handle: held.wait(5), wait=0.1)
        with self.assertRaises(trail.Unwritten):
            t.write(**CALL)

    def test_too_many_waiting_records_refuse_at_once(self):
        t = self.open()
        held, started = threading.Event(), threading.Event()
        self.addCleanup(held.set)
        t.sync, t.wait = lambda handle: (started.set(), held.wait(10)), 10
        callers = [threading.Thread(target=lambda: t.write(**CALL)) for _ in range(3)]
        with unittest.mock.patch.object(trail, "MAX_WAITING", 2):
            callers[0].start()
            self.assertTrue(started.wait(5))
            for c in callers[1:]:
                c.start()
            until = time.monotonic() + 5
            while len(t.waiting) < 2:
                self.assertLess(time.monotonic(), until)
                time.sleep(0.01)
            began = time.monotonic()
            with self.assertRaises(trail.Unwritten):
                t.write(**CALL)
            self.assertLess(time.monotonic() - began, 5)
        held.set()
        for c in callers:
            c.join(10)
        self.assertEqual(trail.export(self.folder)[0], 3)

    def test_a_disk_that_hangs_or_stays_full_is_not_healthy(self):
        t = self.open(wait=0.2)
        t.write(**CALL)
        held = threading.Event()
        self.addCleanup(held.set)
        good, t.sync = t.sync, lambda handle: held.wait(10)
        with self.assertRaises(trail.Unwritten):
            t.write(**CALL)
        self.assertFalse(t.healthy())
        t.sync = good
        held.set()
        t.write(**CALL)
        self.assertTrue(t.healthy())

    def test_a_full_disk_stays_unhealthy_until_it_takes_data_and_the_trail_stays_whole(self):
        class Full:
            """Takes half of what it is given, then nothing."""
            def __init__(self, file):
                self.file = file

            def write(self, data):
                self.file.write(data[:len(data) // 2])
                raise OSError(28, "full")

            def __getattr__(self, name):
                return getattr(self.file, name)

        t = self.open()
        t.write(**CALL)
        good, t.sync = t.sync, lambda handle: (_ for _ in ()).throw(OSError(28, "full"))
        t.file = Full(t.file)
        with self.assertRaises(trail.Unwritten):
            t.write(**CALL)
        for _ in range(2):
            with self.assertRaises(OSError):
                t.append([])
        self.assertFalse(t.healthy())
        self.assertFalse((self.folder / "probe").exists())
        t.sync = good
        t.append([])
        t.write(**CALL)
        self.assertTrue(t.healthy())
        self.assertEqual(trail.export(self.folder), (2, t.hash))

    def test_a_failed_flush_is_rewritten_not_trusted(self):
        t = self.open()
        t.write(**CALL)
        good = t.sync

        def fail(handle):
            raise OSError(28, "full")

        t.sync = fail
        with self.assertRaises(trail.Unwritten):
            t.write(**CALL | {"tool": "lost"})
        self.assertFalse(t.healthy())
        t.sync = good
        t.write(**CALL | {"tool": "kept"})
        self.assertTrue(t.healthy())
        self.assertEqual([r["tool"] for r in self.rows()], ["lookup", "kept"])
        self.assertEqual(trail.export(self.folder)[0], 2)
        self.assertEqual([e["state"] for e in self.said], ["failing", "writing"])

    def test_many_callers_share_flushes_and_keep_one_chain(self):
        flushes = []

        def sync(handle):
            flushes.append(1)
            time.sleep(0.01)

        t = self.open(sync=sync, wait=20)
        callers = [threading.Thread(target=lambda: [t.write(**CALL) for _ in range(10)]) for _ in range(20)]
        for c in callers:
            c.start()
        for c in callers:
            c.join(20)
        self.assertEqual(trail.export(self.folder)[0], 200)
        self.assertLess(len(flushes), 100)

    def test_continues_after_a_restart_and_cuts_an_incomplete_line(self):
        t = self.open()
        t.write(**CALL)
        t.close()
        for torn in (b'{"number": 2, "ti', b"x"):
            with open(trail.files(self.folder)[0], "ab") as f:
                f.write(torn)
            t = self.open()
            t.write(**CALL)
            t.close()
        self.assertEqual(trail.export(self.folder)[0], 3)

    def test_continues_after_a_day_with_nothing_confirmed(self):
        t = self.open()
        t.write(**CALL)
        t.close()
        (self.folder / "2026-01-31.jsonl").write_bytes(b'{"half')
        self.at += timedelta(days=1)
        self.open().write(**CALL)
        self.assertEqual(trail.export(self.folder)[0], 2)

    def test_continues_after_several_days_with_nothing_confirmed(self):
        t = self.open()
        t.write(**CALL)
        t.close()
        for name in ("2026-01-31", "2026-02-01"):
            (self.folder / f"{name}.jsonl").write_bytes(b"")
        self.at += timedelta(days=2)
        self.open().write(**CALL)
        self.assertEqual([r["number"] for r in self.rows()], [1, 2])
        self.assertEqual(trail.export(self.folder)[0], 2)

    def test_a_failed_flush_at_the_end_of_a_day_leaves_nothing_behind(self):
        t = self.open()
        t.write(**CALL)

        def broken(handle):
            raise OSError(5, "io")

        good, t.sync = t.sync, broken
        with self.assertRaises(trail.Unwritten):
            t.write(**CALL)
        t.sync = good
        self.at += timedelta(days=1)
        t.write(**CALL)
        self.assertEqual([r["number"] for r in self.rows()], [1, 2])
        self.assertEqual(trail.export(self.folder)[0], 2)

    def test_does_not_start_on_a_damaged_trail(self):
        t = self.open()
        t.write(**CALL)
        t.write(**CALL)
        t.close()
        file = trail.files(self.folder)[0]
        file.write_bytes(file.read_bytes().replace(b'"u1"', b'"u2"', 1))
        with self.assertRaises(trail.Damaged):
            self.open()

    def test_days_follow_one_chain_and_old_ones_expire(self):
        t = self.open()
        for _ in range(4):
            t.write(**CALL)
            self.at += timedelta(days=1)
        self.assertEqual([p.name for p in trail.files(self.folder)],
                         ["2026-01-31.jsonl", "2026-02-01.jsonl", "2026-02-02.jsonl"])
        self.assertEqual(trail.export(self.folder)[0], 4)
        closed = [e for e in self.said if e["state"] == "day closed"]
        self.assertEqual([e["number"] for e in closed], [1, 2, 3])
        self.assertEqual(self.rows()[1]["previous"], closed[1]["hash"])
        for path, event in zip(trail.files(self.folder), closed[1:]):
            self.assertEqual(hashlib.sha256(path.read_bytes().splitlines(keepends=True)[-1]).hexdigest(), event["hash"])
        self.assertIn({"event": "audit", "state": "expired", "day": "2026-01-30"}, self.said)

    def test_a_clock_set_back_stays_in_the_last_file(self):
        t = self.open()
        t.write(**CALL)
        self.at -= timedelta(days=5)
        t.write(**CALL)
        self.assertEqual(len(trail.files(self.folder)), 1)
        self.assertEqual(trail.export(self.folder)[0], 2)

    def test_a_missing_beginning_shows_before_and_after_expiry(self):
        t = self.open()
        for day in range(3):
            t.write(**CALL)
            t.write(**CALL)
            self.at += timedelta(days=1)
        for expired in (False, True):
            with self.subTest(expired=expired):
                if expired:
                    self.at += timedelta(days=1)
                    t.write(**CALL)
                    self.assertGreater(json.loads((self.folder / trail.BEGINNING).read_bytes())["number"], 0)
                self.assertEqual(trail.export(self.folder)[0], t.number)
                first = trail.files(self.folder)[0]
                whole = first.read_bytes()
                for left in (whole.splitlines(keepends=True)[1], b""):
                    first.write_bytes(left)
                    with self.assertRaises(trail.Damaged):
                        trail.export(self.folder)
                first.write_bytes(whole)

    def test_expiry_that_stops_halfway_leaves_a_whole_trail(self):
        t = self.open()
        for _ in range(2):
            t.write(**CALL)
            self.at += timedelta(days=1)
        self.at += timedelta(days=5)
        unlink = Path.unlink

        def stuck(path, **options):
            if path.name == "2026-01-31.jsonl":
                raise OSError(5, "io")
            unlink(path, **options)

        with unittest.mock.patch.object(Path, "unlink", stuck):
            with self.assertRaises(trail.Unwritten):
                t.write(**CALL)
            self.assertFalse(t.healthy())
        self.assertEqual(json.loads((self.folder / trail.BEGINNING).read_bytes())["number"], 2)
        self.assertEqual([p.name for p in trail.files(self.folder)], ["2026-01-31.jsonl", "2026-02-06.jsonl"])
        self.assertEqual(trail.export(self.folder)[0], 2)
        t.close()
        # Nothing but the beginning says where to go on once the old days are gone.
        t = self.open()
        t.append([])
        self.assertEqual([p.stat().st_size for p in trail.files(self.folder)], [0])
        t.close()
        t = self.open()
        t.write(**CALL)
        self.assertEqual([r["number"] for r in self.rows()], [3])
        self.assertEqual(trail.export(self.folder)[0], 3)

    def test_a_clock_set_back_does_not_bring_an_expired_day_back(self):
        t = self.open()
        for _ in range(2):
            t.write(**CALL)
            self.at += timedelta(days=1)
        self.at += timedelta(days=5)
        unlink = Path.unlink

        def stuck(path, **options):
            if path.suffix == ".jsonl":
                raise OSError(5, "io")
            unlink(path, **options)

        with unittest.mock.patch.object(Path, "unlink", stuck):
            with self.assertRaises(trail.Unwritten):
                t.write(**CALL)
        t.close()
        # Now only the older of the two leftover days is out of date by the clock.
        self.at -= timedelta(days=5)
        t = self.open()
        t.write(**CALL)
        self.assertEqual(trail.export(self.folder)[0], 3)
        self.assertEqual([r["number"] for r in self.rows()], [3])

    def test_the_file_being_written_never_expires(self):
        t = self.open()
        t.write(**CALL)
        t.close()
        # Long idle, then a failed disk that comes back before the first call of the new day.
        self.at += timedelta(days=9)
        t = self.open()
        t.append([])
        self.assertEqual(len(self.rows()), 1)
        t.write(**CALL)
        self.assertEqual([r["number"] for r in self.rows()], [2])
        self.assertEqual(trail.export(self.folder)[0], 2)

    def test_expiry_does_not_cover_up_a_missing_record(self):
        t = self.open()
        for _ in range(3):
            t.write(**CALL)
            t.write(**CALL)
            self.at += timedelta(days=1)
        t.close()
        first, second, _ = trail.files(self.folder)
        second.write_bytes(second.read_bytes().splitlines(keepends=True)[1])
        t = self.open()
        # Both sides of the hole stay, whenever their time comes, and calls go on.
        for _ in range(2):
            t.write(**CALL)
            self.assertEqual(trail.files(self.folder)[:2], [first, second])
            with self.assertRaises(trail.Damaged):
                trail.export(self.folder)
            self.at += timedelta(days=5)
        self.assertEqual([e["reason"] for e in self.said if e["state"] == "damaged"],
                         ["2026-01-31.jsonl line 1: does not follow the record before it"] * 2)

    def test_a_short_write_of_the_beginning_deletes_nothing(self):
        t = self.open()
        t.write(**CALL)
        self.at += timedelta(days=5)
        make = trail.new_file

        def short(path):
            f = make(path)
            full = unittest.mock.Mock(wraps=f)
            full.__enter__, full.__exit__ = lambda s: s, lambda s, *a: f.close()
            full.write = unittest.mock.Mock(side_effect=[f.write(b"{"), OSError(28, "full")])
            return full

        with unittest.mock.patch.object(trail, "new_file", short):
            with self.assertRaises(trail.Unwritten):
                t.write(**CALL)
        self.assertFalse((self.folder / trail.BEGINNING).exists())
        self.assertEqual(trail.export(self.folder)[0], 1)
        t.write(**CALL)
        self.assertEqual(trail.export(self.folder)[0], 2)
        self.assertEqual([r["number"] for r in self.rows()], [2])

    def test_health_returns_by_itself_and_only_with_a_whole_trail(self):
        with unittest.mock.patch.object(trail, "RETRY", 0.05):
            t = self.open()
            t.write(**CALL)
            confirmed, good = t.hash, t.sync
            full = [True]

            def sync(handle):
                if full[0]:
                    raise OSError(28, "full")
                good(handle)

            t.sync = sync
            with self.assertRaises(trail.Unwritten):
                t.write(**CALL)
            # Half a record, as a full disk leaves it.
            path = trail.files(self.folder)[0]
            path.write_bytes(path.read_bytes()[:-50])
            time.sleep(0.3)
            self.assertFalse(t.healthy())
            full[0] = False
            until = time.monotonic() + 5
            while not t.healthy():
                self.assertLess(time.monotonic(), until)
                time.sleep(0.01)
            self.assertEqual(trail.export(self.folder), (1, confirmed))

    def test_export_prints_what_it_checked_while_a_record_is_replaced(self):
        t = self.open()
        t.write(**CALL)
        path = trail.files(self.folder)[0]
        lookup = path.read_bytes()
        replaced = lookup.replace(b'"lookup"', b'"remove"')
        path.write_bytes(replaced)
        # Each try reads the end twice.
        for states, tool in (([lookup, replaced, replaced, replaced], "remove"), ([lookup, replaced] * 3, None)):
            with self.subTest(tool=tool), unittest.mock.patch.object(trail.Newest, "end", side_effect=states), \
                    unittest.mock.patch.object(trail.time, "sleep"), redirect_stdout(io.StringIO()) as out:
                if tool:
                    self.assertEqual(trail.export(self.folder, "north")[1], hashlib.sha256(replaced).hexdigest())
                    self.assertEqual(json.loads(out.getvalue())["tool"], tool)
                else:
                    with self.assertRaises(trail.Damaged):
                        trail.export(self.folder, "north")
                    self.assertEqual(out.getvalue(), "")

    def test_a_long_day_is_read_with_little_memory(self):
        t = self.open()
        for n in range(30):
            t.write(**CALL | {"subject": f"u{n}"})
        path, = trail.files(self.folder)
        with unittest.mock.patch.object(trail, "TAIL", 1000), redirect_stdout(io.StringIO()) as out:
            with open(path, "rb") as f:
                self.assertLessEqual(len(trail.Newest(path, f).tail.getvalue()), 1000)
            self.assertEqual(trail.export(self.folder, "north"), (30, t.hash))
        self.assertEqual([json.loads(line)["subject"] for line in out.getvalue().splitlines()],
                         [f"u{n}" for n in range(30)])

    def test_a_day_that_ended_never_changes_though_the_next_did_not_start(self):
        t = self.open()
        t.write(**CALL)
        ended = trail.files(self.folder)[0]
        kept = ended.read_bytes()
        self.at += timedelta(days=1)
        with unittest.mock.patch.object(trail, "sync_folder", side_effect=OSError(5, "io")):
            with self.assertRaises(trail.Unwritten):
                t.write(**CALL)
        self.at -= timedelta(days=1)
        t.write(**CALL)
        self.assertEqual(ended.read_bytes(), kept)
        self.assertEqual(trail.export(self.folder), (2, t.hash))

    def test_a_beginning_that_leaves_out_records_is_damage(self):
        t = self.open()
        for _ in range(3):
            t.write(**CALL)
            self.at += timedelta(days=1)
        t.close()
        days = {p: p.read_bytes() for p in trail.files(self.folder)}
        (self.folder / "2026-02-02.jsonl").write_bytes(b"")
        # Record 3 is the last one that is left out.
        for number, digest in ((1, "a" * 64), (3, "a" * 64), (2, t.hash)):
            with self.subTest(number=number):
                (self.folder / trail.BEGINNING).write_text(
                    json.dumps({"day": "2026-02-02", "number": number, "hash": digest}), encoding="utf-8")
                with self.assertRaises(trail.Damaged):
                    self.open()
                with self.assertRaises(trail.Damaged):
                    trail.export(self.folder)
                self.assertEqual({p: p.read_bytes() for p in days}, days)

    def test_a_day_that_grows_fast_is_not_damage(self):
        t = self.open()
        t.write(**CALL)
        path, = trail.files(self.folder)
        first = path.read_bytes()
        for _ in range(20):
            t.write(**CALL)
        whole = path.read_bytes()
        path.write_bytes(first[:-9])
        with unittest.mock.patch.object(trail, "TAIL", 700), \
                unittest.mock.patch.object(trail.time, "sleep", lambda seconds: path.write_bytes(whole)):
            self.assertEqual(trail.export(self.folder), (21, t.hash))

    def test_a_beginning_later_than_every_record_is_damage(self):
        t = self.open()
        t.write(**CALL)
        self.at += timedelta(days=5)
        t.write(**CALL)
        t.close()
        path, = trail.files(self.folder)
        kept, begin = path.read_bytes(), self.folder / trail.BEGINNING
        good = json.loads(begin.read_bytes())
        for wrong in (good | {"day": "2026-03-01"}, good | {"day": 5}, good | {"number": "1"}, good | {"hash": "x"}, []):
            begin.write_text(json.dumps(wrong), encoding="utf-8")
            with self.assertRaises(trail.Damaged):
                trail.export(self.folder)
            with self.assertRaises(trail.Damaged):
                self.open()
            self.assertEqual(path.read_bytes(), kept)

    def test_a_changed_last_record_of_a_day_is_kept(self):
        for more in (True, False):
            with self.subTest(followed=more), tempfile.TemporaryDirectory() as folder:
                self.folder, self.said = Path(folder), []
                self.at = datetime(2026, 1, 30, 12, tzinfo=timezone.utc)
                t = self.open()
                t.write(**CALL)
                self.at += timedelta(days=1)
                if more:
                    t.write(**CALL)
                first = trail.files(self.folder)[0]
                first.write_bytes(first.read_bytes().replace(b'"u1"', b'"u2"'))
                self.at += timedelta(days=2)
                t.write(**CALL)
                self.assertIn(first, trail.files(self.folder))
                self.assertIn("damaged", [e["state"] for e in self.said])
                with self.assertRaises(trail.Damaged):
                    trail.export(self.folder)
                t.close()

    def test_a_day_that_ended_is_logged_though_the_service_stopped(self):
        t = self.open()
        t.write(**CALL)
        t.close()
        (self.folder / "2026-01-31.jsonl").write_bytes(b"")
        self.said.clear()
        self.open()
        last = trail.files(self.folder)[0].read_bytes()
        self.assertEqual([(e["state"], e["hash"]) for e in self.said], [("day closed", hashlib.sha256(last).hexdigest())])

    def test_a_disk_that_takes_nothing_is_an_error(self):
        with self.assertRaises(OSError):
            trail.write_all(unittest.mock.Mock(write=lambda data: 0), b"x")

    def test_export_while_calls_are_recorded(self):
        t, stop, failed = self.open(wait=20), threading.Event(), []

        def calls():
            while not stop.is_set():
                try:
                    t.write(**CALL)
                except trail.Unwritten as error:
                    failed.append(error)

        writer = threading.Thread(target=calls)
        writer.start()
        try:
            seen = []
            for _ in range(10):
                with redirect_stdout(io.StringIO()) as out:
                    seen.append(trail.export(self.folder, "north")[0])
                self.assertEqual(len(out.getvalue().splitlines()), seen[-1])
        finally:
            stop.set()
            writer.join(20)
        self.assertEqual((failed, seen), ([], sorted(seen)))

    def test_anything_but_a_plain_file_is_left_alone(self):
        (self.folder / "2020-01-01.jsonl").mkdir()
        with self.assertRaises(trail.Damaged):
            self.open()
        self.assertTrue((self.folder / "2020-01-01.jsonl").is_dir())

    def test_a_damaged_trail_exports_nothing(self):
        t = self.open()
        for _ in range(3):
            t.write(**CALL)
        t.close()
        file = trail.files(self.folder)[0]
        whole = file.read_bytes()
        lines = whole.splitlines(keepends=True)
        for damaged in (whole[:-3] + b"0}\n", b"".join([lines[0], lines[1].replace(b'"u1"', b'"u2"'), lines[2]])):
            file.write_bytes(damaged)
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertEqual(trail.main([str(self.folder), "export", "--company", "north"]), 1)
            self.assertEqual(out.getvalue(), "")

    def test_changed_removed_and_moved_records_show(self):
        t = self.open()
        for n in range(4):
            t.write(**CALL | {"subject": f"u{n}"})
        t.close()
        file = trail.files(self.folder)[0]
        lines = file.read_bytes().splitlines(keepends=True)
        for name, changed in {
                "changed": [lines[0].replace(b"u0", b"u9"), *lines[1:]], "removed": [lines[0], *lines[2:]],
                "moved": [lines[0], lines[2], lines[1], lines[3]], "cut": [*lines[:3], lines[3][:-9]],
                "nonsense": [*lines[:2], b"[]\n"]}.items():
            with self.subTest(name):
                file.write_bytes(b"".join(changed))
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(trail.main([str(self.folder), "verify"]), 1)
                self.assertIn(file.name, err.getvalue())
                self.assertNotIn("u9", err.getvalue())

    def test_export_beside_the_writer_waits_for_the_line_being_written(self):
        t = self.open()
        t.write(**CALL)
        t.write(**CALL)
        path = self.folder / "2026-01-30.jsonl"
        whole = path.read_bytes()
        path.write_bytes(whole[:-40])
        with self.assertRaises(trail.Damaged):
            trail.export(self.folder)

        def finish(seconds):
            # The first try failed halfway; the next one wrote another time into the same record.
            path.write_bytes(whole[:-90] + b" " * 50 + whole[-90:-40])
            path.write_bytes(whole)

        with unittest.mock.patch.object(trail.time, "sleep", finish):
            self.assertEqual(trail.export(self.folder), (t.number, t.hash))

    def test_export_prints_one_company_and_the_days_asked(self):
        t = self.open()
        for company in ("north", "south"):
            t.write(**CALL | {"company": company})
        self.at += timedelta(days=1)
        t.write(**CALL)
        t.close()

        def export(*args):
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                self.assertEqual(trail.main([str(self.folder), "export", *args]), 0)
            self.assertIn(f"record 3, hash {t.hash}", err.getvalue())
            return [json.loads(line)["number"] for line in out.getvalue().splitlines()]

        self.assertEqual(export("--company", "north"), [1, 3])
        self.assertEqual(export("--company", "south"), [2])
        self.assertEqual(export("--company", "north", "--from", "2026-01-31"), [3])
        self.assertEqual(export("--company", "north", "--to", "2026-01-30"), [1])
        self.assertEqual(export("--company", "nor"), [])

    @unittest.skipIf(os.name == "nt", "Windows has no such limit")
    def test_more_days_than_a_process_may_open_at_first(self):
        import resource
        limits = resource.getrlimit(resource.RLIMIT_NOFILE)
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, limits)
        with tempfile.TemporaryDirectory() as folder:
            number, previous = 0, trail.START
            for n in range(80):
                at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=n)
                number += 1
                row = {"number": number, "previous": previous, "time": at.isoformat(), "company": "north", "subject": "u",
                       "server": "s", "tool": "t", "decision": "allowed"}
                line = json.dumps(row).encode() + b"\n"
                previous = hashlib.sha256(line).hexdigest()
                Path(folder, f"{at.date()}.jsonl").write_bytes(line)
            resource.setrlimit(resource.RLIMIT_NOFILE, (40, limits[1]))
            self.assertEqual(trail.export(folder), (80, previous))


if __name__ == "__main__":
    unittest.main()
