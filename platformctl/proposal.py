"""Compose one proposed registration without reading or changing the active registry."""
import json
import tomllib

from .common import Invalid
from .registry import BUDGETS, METADATA, SCOPE, Registry


def read(path, role, fields):
    try:
        with open(path, "rb") as source:
            data = tomllib.load(source)
    except OSError:
        raise Invalid(f"proposal: cannot read {role} file, check the path and permissions") from None
    except (ValueError, RecursionError, OverflowError):
        raise Invalid(f"proposal: expected valid UTF-8 TOML in {role} file") from None
    if set(data) != set(fields):
        raise Invalid(f"proposal: check required and unexpected fields in {role} file")
    return data


def check_budgets(row):
    # The local service's quota counter requires exact integer arithmetic.
    if any(row[field] > (1 << 53) - 1 for field in BUDGETS):
        raise Invalid("proposal: budgets must not exceed 2^53 - 1")


def propose(request_file, route_file):
    request = read(request_file, "request", (*METADATA, "requested_aliases"))
    selection = read(route_file, "routes", (*SCOPE, "routes"))
    for field in SCOPE:
        if not isinstance(request[field], str) or request[field] != selection[field]:
            raise Invalid(f"proposal: {field} must match in both files")

    row = {field: request[field] for field in METADATA}
    row["allowed_aliases"] = request["requested_aliases"]
    row["routes"] = selection["routes"]
    data = {"application": [row]}
    try:
        Registry(data)
    except Invalid:
        # Registry diagnostics can include untrusted keys from either input.
        raise Invalid("proposal: check ownership, scope, classification, budgets and exact alias routes") from None

    check_budgets(row)

    # Validated identifiers are ASCII. Quote every alias so a dot stays part of the key.
    aliases = sorted(row["allowed_aliases"])
    lines = ["[[application]]"]
    for field in METADATA:
        lines.append(f"{field} = {json.dumps(row[field])}")
    lines.append(f"allowed_aliases = {json.dumps(aliases)}")
    for alias in aliases:
        lines.extend(("", f"[application.routes.{json.dumps(alias)}]"))
        for key in ("provider", "deployment"):
            lines.append(f"{key} = {json.dumps(row['routes'][alias][key])}")
    text = "\n".join(lines)
    try:
        parsed = tomllib.loads(text)
        Registry(parsed)
    except (Invalid, ValueError, RecursionError, OverflowError):
        raise Invalid("proposal: cannot validate the generated registration") from None
    if parsed != {"application": [dict(row, allowed_aliases=aliases)]}:
        raise Invalid("proposal: generated registration does not match the inputs")
    return text


def command(args):
    if len(args.routes) != 1:
        raise Invalid("proposal: specify --routes exactly once")
    print(propose(args.request, args.routes[0]))
    return 0
