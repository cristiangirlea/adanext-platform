"""The access module's audit trail: one record for each tool call, on disk before the gateway may pass
the call on. Each record holds the hash of the one before, so a changed or missing record shows.

  python trail.py FOLDER verify
  python trail.py FOLDER export --company NAME [--from YYYY-MM-DD] [--to YYYY-MM-DD]

Both check the chain; `export` prints one company's records as JSON lines. They only read.
Standard library only: it runs as a mounted file."""
import argparse
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import threading
import time


FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.jsonl")
START = "0" * 64
# Where the kept records begin once older days have expired.
BEGINNING = "beginning.json"
FIELDS = {"number", "time", "company", "subject", "server", "tool", "decision", "previous"}
# More waiting records than this means the disk cannot keep up; the calls are refused.
MAX_WAITING = 2000
# More bytes than one batch of records, the only part of a file that may still be replaced.
TAIL = 16 * 1024 * 1024
# Seconds between looks at a failed disk while no call arrives.
RETRY = 5


class Damaged(Exception):
    """The trail is not as it was written. The message names a file and line, never a person."""


class Unwritten(Exception):
    """The record is not known to be on disk, so the call must not go on."""


def files(folder):
    found = sorted(p for p in Path(folder).iterdir() if FILE.fullmatch(p.name))
    for path in found:
        # The writer makes plain files only, and must not cut or delete anything else.
        if path.is_symlink() or not path.is_file():
            raise Damaged(f"{path.name}: not a plain file")
    return found


def records(f, name, number=None, previous=None):
    """Yield (record, its hash) for one open file, checking each against the one before."""
    f.seek(0)
    for at, line in enumerate(iter(f.readline, b""), 1):
        where = f"{name} line {at}"
        if not line.endswith(b"\n"):
            raise Damaged(f"{where}: incomplete")
        try:
            record = json.loads(line)
        except ValueError:
            raise Damaged(f"{where}: not a record") from None
        if not isinstance(record, dict) or set(record) != FIELDS or type(record["number"]) is not int:
            raise Damaged(f"{where}: not a record")
        if (number is not None and record["number"] != number + 1) or \
                (previous is not None and record["previous"] != previous):
            raise Damaged(f"{where}: does not follow the record before it")
        number, previous = record["number"], hashlib.sha256(line).hexdigest()
        yield record, previous


def beginning(folder):
    """(first day, number and hash of the record before it) of the kept trail."""
    try:
        kept = json.loads((Path(folder) / BEGINNING).read_bytes())
        day_one, number, digest = kept["day"], kept["number"], kept["hash"]
        if date.fromisoformat(day_one).isoformat() != day_one or type(number) is not int or \
                not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError
        return day_one, number, digest
    except FileNotFoundError:
        return "", 0, START
    except (ValueError, KeyError, TypeError):
        raise Damaged(f"{BEGINNING}: not readable") from None


def since(paths, day_one):
    """The days that are kept. The newest is never expired, so a beginning after it is wrong."""
    kept = [p for p in paths if p.name[:10] >= day_one]
    if paths and not kept:
        raise Damaged(f"{BEGINNING}: later than every record")
    return kept


def check_expired(f, name, number, digest):
    """A day before the beginning ends with the record it names or an earlier one, or it is wrong."""
    f.seek(max(0, f.seek(0, os.SEEK_END) - 65536))
    lines = f.read().splitlines(keepends=True)
    try:
        last = json.loads(lines[-1])["number"] if lines else 0
        if last > number or lines and last == number and hashlib.sha256(lines[-1]).hexdigest() != digest:
            raise Damaged(f"{BEGINNING}: does not follow {name}")
    except (ValueError, KeyError, TypeError):
        raise Damaged(f"{name}: the last line is not a record") from None


def new_file(path):
    # Never through a link or into a file that is already there.
    path.unlink(missing_ok=True)
    return open(path, "xb", buffering=0)


def write_all(f, data):
    # One write may take only a part.
    view = memoryview(data)
    while view:
        done = f.write(view)
        if not done:
            raise OSError("nothing written")
        view = view[done:]


def sync_folder(folder):
    # A new or removed name is lasting only once its folder is; Windows cannot open one.
    if os.name == "posix":
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


class Trail:
    """One writer for one folder. `write` returns only once the record is on disk."""

    def __init__(self, folder, days, say, *, now=lambda: datetime.now(timezone.utc), sync=os.fsync, wait=1.5):
        self.folder, self.days, self.say = Path(folder), days, say
        self.now, self.sync, self.wait = now, sync, wait
        self.lock = threading.Condition()
        self.waiting, self.closing, self.trouble = [], False, None
        # The day's file and how much of it is confirmed to be on disk.
        self.file, self.name, self.size = None, "", 0
        # The day whose first write also deletes expired days.
        self.cleaned = None
        # When the batch being written began.
        self.began = None
        self.recover()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def recover(self):
        """Continue after the last complete record. An incomplete last line was never confirmed."""
        day_one, self.number, self.hash = beginning(self.folder)
        paths = files(self.folder)
        found = since(paths, day_one)
        for path in paths:
            if path not in found:
                with open(path, "rb") as f:
                    check_expired(f, path.name, self.number, self.hash)
        if not found:
            return
        last = found[-1]
        raw_end = last.stat().st_size
        with open(last, "rb+") as f:
            f.seek(max(0, raw_end - 1))
            if raw_end and f.read(1) != b"\n":
                f.seek(0)
                end = 0
                for line in f:
                    if line.endswith(b"\n"):
                        end += len(line)
                f.truncate(end)
                f.flush()
                os.fsync(f.fileno())
        self.name, self.size = last.name, last.stat().st_size
        # A day whose flushes all failed leaves an empty file.
        for path in reversed(found):
            if path.stat().st_size:
                with open(path, "rb") as f:
                    for record, digest in records(f, path.name):
                        self.number, self.hash = record["number"], digest
                break
        if self.number and not self.size:
            # The stop may have come before the day that ended was logged.
            self.say(event="audit", state="day closed", number=self.number, hash=self.hash)

    def write(self, **fields):
        item = [fields, threading.Event(), False]
        with self.lock:
            if self.closing or len(self.waiting) >= MAX_WAITING:
                raise Unwritten
            self.waiting.append(item)
            self.lock.notify()
        # A late write may still land: a record means the call was permitted, not that it ran.
        if not item[1].wait(self.wait) or not item[2]:
            raise Unwritten

    def healthy(self):
        began = self.began
        return self.trouble is None and self.thread.is_alive() and \
            (began is None or time.monotonic() - began < self.wait)

    def close(self):
        with self.lock:
            self.closing = True
            self.lock.notify()
        self.thread.join(5)

    def run(self):
        while True:
            with self.lock:
                # Waking without work retries a failed disk, so health returns on its own.
                while not self.waiting and not self.closing:
                    if not self.lock.wait(RETRY) and self.trouble:
                        break
                batch, self.waiting = self.waiting, []
                if not batch and self.closing:
                    break
            self.began = time.monotonic()
            try:
                self.append([item[0] for item in batch])
                saved = True
            except Exception as error:
                saved = False
                self.report(f"cannot write: {type(error).__name__}")
            else:
                self.report(None)
            self.began = None
            for item in batch:
                item[2] = saved
                item[1].set()
        if self.file:
            self.file.close()

    def probe(self):
        """Whether a failed disk takes data again. Leaves only confirmed records in the trail."""
        path = self.folder / "probe"
        try:
            with new_file(path) as f:
                write_all(f, bytes(4096))
                self.sync(f.fileno())
        finally:
            path.unlink(missing_ok=True)
        if self.name:
            self.settle()
            self.clean()

    def settle(self):
        """Remove what a failed flush may have left behind the last confirmed record."""
        with open(self.folder / self.name, "rb+") as f:
            f.truncate(self.size)
            self.sync(f.fileno())

    def clean(self):
        if self.cleaned != self.name:
            self.expire()
            self.cleaned = self.name

    def append(self, batch):
        if not batch:
            return self.probe()
        moment = self.now()
        name = moment.strftime("%Y-%m-%d") + ".jsonl"
        if self.file is None or name > self.name:
            self.open(name)
        self.clean()
        number, digest, out = self.number, self.hash, []
        stamp = moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        for fields in batch:
            number += 1
            line = json.dumps({"number": number, "time": stamp, **fields, "previous": digest}).encode() + b"\n"
            digest = hashlib.sha256(line).hexdigest()
            out.append(line)
        data = b"".join(out)
        try:
            # After a failed flush the system may call lost pages clean, so always write again from
            # the last confirmed byte.
            self.file.seek(self.size)
            self.file.truncate()
            write_all(self.file, data)
            self.sync(self.file.fileno())
        except Exception:
            self.file.close()
            self.file = None
            raise
        self.number, self.hash, self.size = number, digest, self.size + len(data)

    def open(self, name):
        if self.file:
            self.file.close()
            self.file = None
        # When the clock went back, the last day's file goes on.
        if name > self.name:
            if self.name:
                self.settle()
            with open(self.folder / name, "ab") as f:
                if f.tell():
                    raise Damaged(f"{name}: has records already")
            if self.name:
                self.say(event="audit", state="day closed", number=self.number, hash=self.hash)
            # From here on the day before never changes again, even when the next line fails.
            self.name, self.size = name, 0
        sync_folder(self.folder)
        self.file = open(self.folder / self.name, "rb+", buffering=0)
        self.file.truncate(self.size)

    def expire(self):
        try:
            start = beginning(self.folder)
            # A day that expired once stays expired, though the clock went back. The file in use never
            # expires, however long no call came.
            oldest = max(start[0], (self.now().date() - timedelta(days=self.days)).isoformat())
            oldest = min(oldest, self.name[:10])
            found = files(self.folder)
            old = [p for p in found if p.name[:10] < oldest]
            if not old:
                return
            # From the end of what goes, so a hole in what stays still shows.
            _, number, digest = start
            with ExitStack() as stack:
                for path, record, link in chain([(p, stack.enter_context(open(p, "rb"))) for p in found], start):
                    if path not in old:
                        # It follows the last record that goes.
                        break
                    number, digest = record["number"], link
                else:
                    if (number, digest) != (self.number, self.hash):
                        raise Damaged(f"{old[-1].name}: the last record changed")
        except Damaged as error:
            # Deleting would hide it. Calls go on: their records are sound.
            return self.say(event="audit", state="damaged", reason=str(error))
        # The new beginning is on disk before a record goes, so a stop in between leaves a whole trail.
        fresh = self.folder / (BEGINNING + ".new")
        with new_file(fresh) as f:
            write_all(f, json.dumps({"day": oldest, "number": number, "hash": digest}).encode())
            os.fsync(f.fileno())
        os.replace(fresh, self.folder / BEGINNING)
        sync_folder(self.folder)
        for path in old:
            path.unlink()
            self.say(event="audit", state="expired", day=path.name[:10])

    def report(self, problem):
        if problem != self.trouble:
            self.trouble = problem
            self.say(event="audit", state="failing" if problem else "writing", **({"reason": problem} if problem else {}))


def chain(found, start):
    """Yield (path, record, its hash) over open files, from where the kept trail begins."""
    day_one, number, previous = start
    kept = since([path for path, _ in found], day_one)
    for path, f in found:
        if path not in kept:
            check_expired(f, path.name, number, previous)
        else:
            for record, digest in records(f, path.name, number, previous):
                number, previous = record["number"], digest
                yield path, record, digest


class Newest:
    """The file that may be written to now, as it stood at one moment. Its end is kept in memory, read
    again until nothing but new records was added since and the last line is complete."""

    def __init__(self, path, f):
        self.file = f
        for _ in range(3):
            self.cut = max(0, path.stat().st_size - TAIL)
            first = self.end(path)
            if self.end(path).startswith(first) and (not first or first.endswith(b"\n")):
                break
            time.sleep(1)
        else:
            raise Damaged(f"{path.name}: the last line is incomplete or still changing")
        if self.cut:
            # Both parts hold whole lines.
            part = first.find(b"\n") + 1
            self.cut, first = self.cut + part, first[part:]
        self.tail = io.BytesIO(first)

    def end(self, path):
        with open(path, "rb") as f:
            f.seek(self.cut)
            return f.read(2 * TAIL)

    def seek(self, _):
        self.file.seek(0)
        self.tail.seek(0)
        self.at = 0

    def readline(self):
        if self.at < self.cut:
            line = self.file.readline()
            self.at += len(line)
            return line
        return self.tail.readline()


def allow_open(count):
    """Copies joined over years are more days than a process may open at first."""
    try:
        import resource
    except ImportError:    # Windows, which allows thousands.
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = count + 64
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted if hard == resource.RLIM_INFINITY else min(wanted, hard), hard))


def export(folder, tenant=None, first="", last="9999-12-31"):
    """Check the whole trail, then print one company's records. Returns the last link."""
    with ExitStack() as stack:
        # Older days no longer change and are held open, so both passes read the same bytes while days
        # expire. The beginning is read after them: a newer one only skips days.
        paths = files(folder)
        allow_open(len(paths))
        found = [(p, stack.enter_context(open(p, "rb"))) for p in paths]
        if found:
            found[-1] = paths[-1], Newest(*found[-1])
        start = beginning(folder)
        _, number, digest = start
        for _, record, digest in chain(found, start):
            number = record["number"]
        if tenant is not None:
            for _, record, _ in chain(found, start):
                if record["company"] == tenant and first <= record["time"][:10] <= last:
                    print(json.dumps(record))
    return number, digest


def day(text):
    return date.fromisoformat(text).isoformat()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("folder")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("verify")
    one = commands.add_parser("export")
    one.add_argument("--company", required=True)
    one.add_argument("--from", dest="first", type=day)
    one.add_argument("--to", dest="last", type=day)
    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            number, digest = export(args.folder)
        else:
            number, digest = export(args.folder, args.company, args.first or "", args.last or "9999-12-31")
    except (Damaged, OSError) as error:
        print(f"trail: {error if isinstance(error, Damaged) else 'cannot be read'}", file=sys.stderr)
        return 1
    print(f"trail: whole up to record {number}, hash {digest}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
