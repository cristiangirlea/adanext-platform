"""Check one offline registration addition against an operator-held review record."""
import hashlib
import json
import tomllib

from .common import Invalid
from .proposal import check_budgets
from .registry import Registry, SCOPE


SNAPSHOTS = ("latest", "candidate", "combined")


def read(path, role):
    try:
        with open(path, "rb") as source:
            return source.read()
    except (OSError, ValueError):
        raise Invalid(f"review: cannot read {role} file, check the path and permissions") from None


def entries(raw, role):
    try:
        data = tomllib.loads(raw.decode("utf-8"))
        Registry(data)
    except (Invalid, ValueError, RecursionError, OverflowError):
        raise Invalid(f"review: check the {role} file for valid UTF-8 registry TOML and unique scopes") from None

    # Compare every validated field, including the routes omitted by registry list.
    # Row order, table key order and alias order do not affect a registration.
    return {tuple(row[key] for key in SCOPE): dict(row, allowed_aliases=sorted(row["allowed_aliases"]))
            for row in data["application"]}


def record(latest, candidate, combined):
    snapshots = {role: read(path, role) for role, path in zip(SNAPSHOTS, (latest, candidate, combined))}
    current, addition, result = (entries(snapshots[role], role) for role in SNAPSHOTS)
    if len(addition) != 1:
        raise Invalid("review: provide exactly one candidate registration")
    check_budgets(next(iter(addition.values())))
    if current.keys() & addition.keys():
        raise Invalid("review: candidate scope already exists in the latest registry")
    if result != (current | addition):
        raise Invalid("review: combined registry must preserve the latest registry and add only the candidate")
    digests = {role: hashlib.sha256(raw).hexdigest() for role, raw in snapshots.items()}
    return json.dumps({"version": 1, "sha256": digests}, sort_keys=True)


def command(args):
    verify = args.operation == "verify"
    for role in SNAPSHOTS + (("record",) if verify else ()):
        if len(getattr(args, role)) != 1:
            raise Invalid(f"review: specify --{role} exactly once")
    text = record(*(getattr(args, role)[0] for role in SNAPSHOTS))
    if verify:
        saved = read(args.record[0], "record")
        expected = text.encode("ascii")
        if saved not in (expected, expected + b"\n", expected + b"\r\n"):
            raise Invalid("review: record does not match, repeat operator review of the three files")
        print("Registry addition matches the review record.")
    else:
        print(text)
    return 0
