"""Validate a complete offline model registry and resolve only explicitly approved routes."""
import json
import re
import tomllib

from .common import Invalid, exact_keys
from .permissions import company

SCOPE = ("company", "application", "environment")
BUDGETS = ("requests_per_minute", "tokens_per_minute")
METADATA = (*SCOPE, "team", "technical_owner", "data_classification", *BUDGETS)
FIELDS = (*METADATA, "allowed_aliases", "routes")
CLASSIFICATIONS = ("public", "internal", "confidential", "restricted")


def identifier(value, where):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value):
        raise Invalid(f"{where}: use letters, digits, dot, underscore or hyphen, starting with a letter or digit")
    return value


def check_table(value, keys, where):
    if not isinstance(value, dict):
        raise Invalid(f"{where}: expected a table")
    if any(not isinstance(key, str) or not key.isascii() or not key.isprintable() for key in value):
        raise Invalid(f"{where}: expected printable ASCII keys")
    exact_keys(value, keys, where)


def scope(tenant, app, environment):
    return company(tenant), identifier(app, "application"), identifier(environment, "environment")


def check_routes(row, where):
    aliases = row["allowed_aliases"]
    if not isinstance(aliases, list) or not aliases:
        raise Invalid(f"{where}.allowed_aliases: expected a nonempty array")
    for alias in aliases:
        identifier(alias, f"{where}.allowed_aliases")
    if len(set(aliases)) != len(aliases):
        raise Invalid(f"{where}.allowed_aliases: duplicate alias")
    routes = row["routes"]
    check_table(routes, aliases, f"{where}.routes")
    checked = {}
    for alias, route in routes.items():
        path = f"{where}.routes.{alias}"
        check_table(route, ("provider", "deployment"), path)
        checked[alias] = {key: identifier(value, f"{path}.{key}") for key, value in route.items()}
    return checked


class Registry:
    """Keep a validated snapshot independent of the source and returned dictionaries."""

    def __init__(self, data):
        check_table(data, ("application",), "registry")
        rows = data["application"]
        if not isinstance(rows, list) or not rows:
            raise Invalid("registry.application: expected a nonempty array of tables")
        self._entries = {}
        for index, row in enumerate(rows, 1):
            where = f"application[{index}]"
            check_table(row, FIELDS, where)
            key = scope(*(row[field] for field in SCOPE))
            if key in self._entries:
                raise Invalid(f"{where}: duplicate company, application and environment")
            for field in ("team", "technical_owner"):
                identifier(row[field], f"{where}.{field}")
            if row["data_classification"] not in CLASSIFICATIONS:
                raise Invalid(f"{where}.data_classification: expected one of {', '.join(CLASSIFICATIONS)}")
            for field in BUDGETS:
                if type(row[field]) is not int or row[field] <= 0:
                    raise Invalid(f"{where}.{field}: expected a positive integer")
            routes = check_routes(row, where)
            metadata = {field: row[field] for field in METADATA}
            self._entries[key] = (metadata, routes)

    def inventory(self):
        return [dict(metadata, allowed_aliases=sorted(routes))
                for _, (metadata, routes) in sorted(self._entries.items())]

    def resolve(self, tenant, app, environment, alias):
        key = scope(tenant, app, environment)
        identifier(alias, "alias")
        if key not in self._entries:
            raise Invalid("registry: no application registered for this company and environment")
        metadata, routes = self._entries[key]
        if alias not in routes:
            raise Invalid("registry: alias not approved for this application and environment")
        return {**metadata, "alias": alias, **routes[alias]}


def load(path):
    try:
        with open(path, "rb") as source:
            data = tomllib.load(source)
    except OSError:
        raise Invalid(f"registry {str(path)!a}: cannot read file, check the path and permissions") from None
    except (ValueError, RecursionError):
        raise Invalid(f"registry {str(path)!a}: expected valid UTF-8 TOML with no duplicate keys or tables") from None
    return Registry(data)


def command(args):
    registry = load(args.file)
    if args.operation == "list":
        output = registry.inventory()
    else:
        for field in (*SCOPE, "alias"):
            if len(getattr(args, field)) != 1:
                raise Invalid(f"registry: specify --{field} exactly once")
        output = registry.resolve(args.company[0], args.application[0], args.environment[0], args.alias[0])
    print(json.dumps(output, sort_keys=True))
    return 0
