"""Encrypted copies of the audit records outside the cluster (decision 0029). Three steps of one job,
each in a container of its own, then `open` for whoever holds the private key:

  python audit_copy.py seal     check the records since the last copy, encrypt them for a certificate
  python audit_copy.py record   after the upload: remember how far the copies reach
  python audit_copy.py open --key KEY.pem --out FOLDER COPIES    decrypt and join one replica's copies

`open` leaves a folder that `trail.py FOLDER verify` and `export` read. Standard library and the
openssl program only."""
import argparse
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trail  # noqa: E402

# One copy, and all copies of one run: what a long gap left goes out over several runs.
PIECE = 64 * 1024 * 1024
RUN = 4 * PIECE
COPY = re.compile(r"(\d{4}-\d{2}-\d{2})\.(\d{12})-(\d{12})\.([0-9a-f]{16})\.([0-9a-f]{16})\.([0-9a-f]{16})\.jsonl\.cms")
STATE = "state.json"
PENDING = "pending.json"


class Refused(Exception):
    """Nothing is copied. The message holds no record and no secret."""


def openssl(*args, **more):
    try:
        return subprocess.run(["openssl", *args], capture_output=True, **more)
    except OSError:
        raise Refused("the openssl program does not run") from None


def certificate(source, path):
    """Keep the certificate at `path` once it is one that can be used. The first digits of its SHA-256."""
    # Read once: the Secret may change while this runs, and a copy's name says which certificate it was.
    text = source.read_bytes()
    if b"PRIVATE" in text:
        raise Refused("recipient.pem holds a private key: replace that key, it is not secret any more")
    path.write_bytes(text)
    key = openssl("x509", "-in", str(path), "-noout", "-pubkey")
    bits = re.search(rb"Public-Key: \((\d+) bit\)", openssl("rsa", "-pubin", "-noout", "-text", input=key.stdout).stdout)
    der = openssl("x509", "-in", str(path), "-outform", "DER")
    if key.returncode or der.returncode or not bits or int(bits[1]) < 3072:
        raise Refused("recipient.pem is not a certificate with an RSA key of 3072 bits or more")
    return hashlib.sha256(der.stdout).hexdigest()[:16]


def encrypt(data, recipient, folder, name):
    part = folder / "part"
    done = openssl("cms", "-encrypt", "-binary", "-stream", "-aes-256-gcm", "-outform", "DER", "-recip", str(recipient),
                   "-keyopt", "rsa_padding_mode:oaep", "-keyopt", "rsa_oaep_md:sha256", "-out", str(part), input=data)
    if done.returncode:
        raise Refused("cannot encrypt the records")
    # The encrypted bytes differ each time, so with their hash in it no two runs ever write one name.
    with open(part, "rb") as f:
        own = hashlib.file_digest(f, "sha256").hexdigest()[:16]
    os.replace(part, folder / f"{name}.{own}.jsonl.cms")


def save(path, value):
    # Two runs may save at once, so each has a file of its own until it is whole.
    fresh = path.with_name(f"{path.name}.{secrets.token_hex(8)}.new")
    try:
        with trail.new_file(fresh) as f:
            trail.write_all(f, json.dumps(value).encode())
            os.fsync(f.fileno())
        os.replace(fresh, path)
    finally:
        fresh.unlink(missing_ok=True)
    trail.sync_folder(path.parent)


def load(path):
    """What is known about the copies, or None before copying was asked for: when that was, when they last
    held every record, for which destination and certificate, up to which record (before the first copy,
    the one before the trail's beginning), and the last copied record of each day."""
    try:
        return checked(json.loads(path.read_bytes()))
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Refused(f"{path.name} is not readable") from None


def checked(state):
    if set(state) != {"asked", "caught_up", "target", "number", "days"} or type(state["asked"]) not in (int, float) or \
            type(state["caught_up"]) not in (int, float, type(None)) or type(state["number"]) not in (int, type(None)) or \
            not (state["target"] is None or re.fullmatch("[0-9a-f]{64}", state["target"])):
        raise ValueError
    for day, (number, digest) in state["days"].items():
        if trail.day(day) != day or type(number) is not int or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError
    return state


class Lines:
    """The whole lines of an open file. An incomplete last one is still being written, or was never
    confirmed. Keeps the line trail.records has just checked."""
    def __init__(self, f):
        self.file, self.line = f, b""

    def seek(self, at):
        self.file.seek(at)

    def readline(self):
        line = self.file.readline()
        self.line = line if line.endswith(b"\n") else b""
        return self.line


def unchanged(path, before, number, digest):
    """Whether this day still goes on from the record before it and ends with the one that was copied last."""
    with open(path, "rb") as f:
        try:
            first = json.loads(f.readline())
            if [first["number"], first["previous"]] != [before[0] + 1, before[1]]:
                return False
        except (ValueError, KeyError, TypeError):
            return False
        f.seek(max(0, f.seek(0, os.SEEK_END) - 65536))
        lines = f.read().splitlines(keepends=True)
    # The hash covers the number, so only a record with this hash is read.
    return bool(lines) and hashlib.sha256(lines[-1]).hexdigest() == digest and json.loads(lines[-1])["number"] == number


def fresh(path, before, copied):
    """Yield (line, number, hash) of the records after the copied one. Every record of the day is checked, from
    the one before it on. Raises Changed when the copied record is not there any more."""
    with open(path, "rb") as f:
        lines, past = Lines(f), copied is None
        for record, digest in trail.records(lines, path.name, *before):
            if past:
                yield lines.line, record["number"], digest
            elif record["number"] == copied[0]:
                if digest != copied[1]:
                    raise Changed
                past = True
    if not past:
        raise Changed


class Changed(Exception):
    """A day no longer holds the record that was copied from it last."""


class Run:
    """The copies one run seals, at most RUN bytes of records in pieces of at most PIECE."""
    def __init__(self, recipient, key, folder):
        self.recipient, self.key, self.folder = recipient, key, folder
        self.total = self.count = 0
        self.held, self.first = [], None

    def add(self, day, line, number, digest):
        """False when the record has no room in this run."""
        if self.total + len(line) > RUN:
            return False
        if self.held and self.size + len(line) > PIECE:
            self.close(day)
        if not self.held:
            self.first, self.size = number, 0
        self.held.append(line)
        self.size += len(line)
        self.total += len(line)
        self.end = [number, digest]
        return True

    def close(self, day):
        if self.held:
            encrypt(b"".join(self.held), self.recipient, self.folder,
                    f"{day}.{self.first:012}-{self.end[0]:012}.{self.end[1][:16]}.{self.key}")
            self.count += 1
            self.held = []


def seal(audit, state_folder, config, sealed, now=None):
    now = now or time.time()
    keys = [config / name for name in ("recipient.pem", "destination")]
    if not any(k.exists() for k in keys):
        return print("copy: no Secret access-audit-copy, so no copy is made")
    path = state_folder / STATE
    state = load(path)
    if state is None:
        # From here on the alert expects copies. Until the first one, it counts from this moment.
        state = {"asked": now, "caught_up": None, "target": None, "number": None, "days": {}}
        save(path, state)
    if state["number"] is None:
        # Kept before anything can fail, so records that expire until the first upload are noticed.
        state["number"] = trail.beginning(audit)[1]
        save(path, state)
        print(f"copy: the first record to copy is {state['number'] + 1}")
    if not all(k.is_file() and k.stat().st_size for k in keys):
        raise Refused("the Secret access-audit-copy lacks one of: recipient.pem destination")
    recipient = sealed / "recipient.pem"
    key = certificate(keys[0], recipient)
    destination = keys[1].read_bytes()
    # The upload reads the Secret by itself, and must find the destination this run counts for.
    (sealed / "destination").write_bytes(destination)
    target = hashlib.sha256(destination.rstrip(b"\n") + b"\n" + key.encode()).hexdigest()
    # Listed first: a day that expires meanwhile is then only skipped.
    files = trail.files(audit)
    day_one, *before = trail.beginning(audit)
    files = trail.since(files, day_one)
    if state["number"] < before[0]:
        print(f"copy: records {state['number'] + 1} to {before[0]} expired before they were copied", file=sys.stderr)
    known = state["days"]
    if state["target"] not in (None, target):
        print(f"copy: another destination or certificate: copying every record from {before[0] + 1} on")
        known = {}
    known = {day: last for day, last in known.items() if day >= day_one}
    gone = sorted(set(known) - {f.name[:10] for f in files})
    if gone:
        raise Refused(f"{gone[0]}: was copied and is not on the volume any more")
    days, again, room = {}, False, True
    run = Run(recipient, key, sealed)
    for file in files:
        day = file.name[:10]
        copied = known.get(day)
        # A closed day whose ends are as they were: nothing to send, unless a day before it changed.
        if copied and not again and day != max(known) and unchanged(file, before, *copied):
            days[day] = before = copied
            continue
        if copied:
            days[day] = copied
        for whole in (False, True):
            try:
                for line, number, digest in fresh(file, before, None if whole else copied):
                    room = run.add(day, line, number, digest)
                    if not room:
                        break
                    days[day] = [number, digest]
                break
            except Changed:
                # A record that was never confirmed may have been copied and then written anew. The day as
                # it is now goes out whole beside the earlier copies.
                print(f"copy: {file.name} changed since it was copied: copying that day again", file=sys.stderr)
                again = True
                del days[day]
        run.close(day)
        # As far as this run came. A day whose flushes all failed is empty.
        before = days.get(day, before)
        if not room:
            # The next run goes on here. Until it reaches them, the days from here on keep what was known, so
            # one that disappears meanwhile still shows.
            days = {**{later: last for later, last in known.items() if later >= day}, **days}
            break
    number, digest = before
    save(sealed / PENDING, {"started": state, "state": {**state, "target": target, "number": number, "days": days,
                                                        "caught_up": now if room else state["caught_up"]}})
    print(f"copy: {run.count} copies sealed for certificate {key}, up to record {number}, hash {digest}")


def record(state_folder, sealed):
    if not (sealed / PENDING).is_file():
        return
    pending = json.loads((sealed / PENDING).read_bytes())
    if load(state_folder / STATE) != pending["started"]:
        # Its copies count there. This run's are at the destination too, so nothing is missing.
        return print("copy: another run finished meanwhile, so its state stays")
    save(state_folder / STATE, checked(pending["state"]))
    print(f"copy: the destination has every record up to {pending['state']['number']}")


def read(path, plain, key):
    """One copy's records, decrypted into `plain` and checked against the copy's own name."""
    name = COPY.fullmatch(path.name)
    try:
        trail.day(name[1])
    except (TypeError, ValueError):
        raise Refused("not named like a copy") from None
    if openssl("cms", "-decrypt", "-binary", "-inform", "DER", "-in", str(path), "-inkey", str(key),
               "-out", str(plain)).returncode:
        raise Refused("does not open with this key, was cut short or was changed")
    first = None
    with open(plain, "rb") as f:
        for row, digest in trail.records(f, path.name):
            first = first or row
    if not first or (first["number"], row["number"], digest[:16]) != (int(name[2]), int(name[3]), name[4]):
        raise Refused("holds other records than its name says")
    return {"day": name[1], "file": plain, "first": first["number"], "previous": first["previous"],
            "last": row["number"], "hash": digest}


def unseal(copies, key, out, first=1):
    """Decrypt, join in order, write the days and check them. Returns what is wrong, one line for each copy."""
    out.mkdir()
    found, wrong = {}, []
    with tempfile.TemporaryDirectory(dir=out.parent) as folder:
        for path in sorted(copies.rglob("*.cms")):
            if path.name in found:
                raise Refused(f"{path.name}: there twice, so these are not one replica's copies")
            try:
                found[path.name] = read(path, Path(folder, path.name), key)
            except (Refused, trail.Damaged) as error:
                wrong.append(f"{path.name}: {error}")
        if not found:
            raise Refused("\n".join(["no copy opens", *wrong]))
        # A day that was copied again overlaps its earlier copies, so join the chain that reaches furthest
        # from the earliest record there is. Later records never have an earlier day.
        after, reach = {}, {}
        for name, c in found.items():
            after.setdefault((c["first"], c["previous"]), []).append(name)
        for name in sorted(found, key=lambda n: found[n]["first"], reverse=True):
            c = found[name]
            then = max((n for n in after.get((c["last"] + 1, c["hash"]), []) if found[n]["day"] >= c["day"]),
                       key=lambda n: reach[n][0], default=None)
            reach[name] = (reach[then][0] if then else c["last"], then)
        lowest = min(c["first"] for c in found.values())
        name = max((n for n in found if found[n]["first"] == lowest), key=lambda n: reach[n][0])
        begin, joined = found[name], set()
        while name:
            joined.add(name)
            with open(found[name]["file"], "rb") as f, open(out / (found[name]["day"] + ".jsonl"), "ab") as to:
                shutil.copyfileobj(f, to)
            name = reach[name][1]
        if begin["first"] > first:
            # The chain cannot show this: the records that are left still follow each other.
            wrong.append(f"the copies begin at record {begin['first']}, not {first}: copies are missing, or the "
                         "records before it expired in the cluster or in the storage. If they did, repeat this with "
                         f"--first {begin['first']}")
        elif begin["first"] < first:
            wrong.append(f"the copies begin at record {begin['first']}, before the {first} you expect")
        if begin["first"] > 1:
            save(out / trail.BEGINNING, {"day": begin["day"], "number": begin["first"] - 1, "hash": begin["previous"]})
        try:
            trail.export(out)
        except trail.Damaged as error:
            wrong.append(f"the joined trail is not whole: {error}")
        return wrong + [f"{n}: holds records that differ from the joined ones, or do not follow them"
                        for n, c in found.items() if n not in joined and not within(c["file"], out / (c["day"] + ".jsonl"))]


def within(part, whole):
    if not whole.is_file():
        return False
    with open(whole, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as view:
        return view.find(part.read_bytes()) >= 0


def main(argv=None, environment=os.environ):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seal")
    commands.add_parser("record")
    one = commands.add_parser("open")
    one.add_argument("--key", type=Path, required=True)
    one.add_argument("--out", type=Path, required=True)
    one.add_argument("--first", type=int, default=1, help="the first record you expect, 1 if not given")
    one.add_argument("copies", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "open":
            wrong = unseal(args.copies, args.key, args.out, args.first)
            for line in wrong:
                print(f"copy: {line}", file=sys.stderr)
            return 1 if wrong else 0
        folders = {k: Path(environment[k]) for k in ("COPY_STATE", "COPY_SEALED")}
        if args.command == "seal":
            seal(Path(environment["COPY_AUDIT"]), folders["COPY_STATE"], Path(environment["COPY_CONFIG"]), folders["COPY_SEALED"])
        else:
            record(folders["COPY_STATE"], folders["COPY_SEALED"])
    except (Refused, trail.Damaged) as error:
        print(f"copy: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"copy: {type(error).__name__}: {error.strerror}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
