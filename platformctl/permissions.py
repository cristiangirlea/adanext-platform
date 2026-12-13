"""Evaluate per-tool group grants against a separate directory for each operation."""
import json
import re

from .common import Invalid, exact_keys, load_toml


def table(value, keys, where):
    if not isinstance(value, dict):
        raise Invalid(f"{where}: expected a table")
    if any(not isinstance(key, str) or not key.isprintable() for key in value):
        raise Invalid(f"{where}: expected printable setting names")
    exact_keys(value, keys, where)


def items(value, where):
    if not isinstance(value, list):
        raise Invalid(f"{where}: expected an array")
    return value


def name(value, where):
    if not isinstance(value, str) or not value.isprintable() or not value or value.strip() != value:
        raise Invalid(f"{where}: expected a nonempty name without surrounding spaces")
    return value


def company(value):
    if value == "unknown" or not re.fullmatch(r"[a-z]([a-z0-9-]{0,38}[a-z0-9])?", name(value, "company")):
        raise Invalid("company: expected a company alias other than unknown")
    return value


def target(value, where):
    if not re.fullmatch(r"[a-zA-Z0-9._-]+", name(value, where)):
        raise Invalid(f"{where}: use letters, digits, dot, underscore or hyphen")
    return value


def path(value):
    parts = name(value, "group").split("/")
    if parts[0] or len(parts) < 2:
        raise Invalid("group: expected a full path starting with /company")
    company(parts[1])
    for part in parts[2:]:
        if name(part, "group segment") in (".", ".."):
            raise Invalid("group: expected named path segments")
    return tuple(parts[1:])


def membership(directory, tenant, subject):
    """Validate the entire snapshot before returning even one membership."""
    table(directory, ("suspended_companies", "member"), "directory")
    suspended = {company(c) for c in items(directory["suspended_companies"], "suspended_companies")}
    seen = set()
    groups = []
    for row in items(directory["member"], "member"):
        table(row, ("company", "subject", "active", "groups"), "member")
        key = company(row["company"]), name(row["subject"], "subject")
        if key in seen:
            raise Invalid("member: duplicate company and subject")
        seen.add(key)
        if type(row["active"]) is not bool:
            raise Invalid("member.active: expected true or false")
        paths = [path(g) for g in items(row["groups"], "member.groups")]
        if any(p[0] != key[0] for p in paths):
            raise Invalid("member.groups: every path must start with the member's company")
        if key == (tenant, subject) and row["active"] and tenant not in suspended:
            groups = paths
    return groups


class Policy:
    """Supply a trusted directory reader. A read or validation failure stops the decision."""

    def __init__(self, policy, read_directory):
        table(policy, ("rule",), "permissions")
        self.read_directory = read_directory
        self.rules = {}
        for rule in items(policy["rule"], "rule"):
            table(rule, ("server", "tool", "group", "effect"), "rule")
            group = path(rule["group"])
            server = target(rule["server"], "rule.server")
            tool = target(rule["tool"], "rule.tool")
            if rule["effect"] not in ("allow", "deny"):
                raise Invalid("rule.effect: expected allow or deny")
            tools = self.rules.setdefault((group[0], server), {})
            tools.setdefault(tool, []).append((group, rule["effect"]))

    def tools(self, tenant, subject, server):
        company(tenant)
        name(subject, "subject")
        target(server, "server")
        groups = membership(self.read_directory(), tenant, subject)
        visible = []
        for tool, rules in self.rules.get((tenant, server), {}).items():
            effects = {effect for group, effect in rules if any(g[:len(group)] == group for g in groups)}
            if effects == {"allow"}:
                visible.append(tool)
        return sorted(visible)

    def allows(self, tenant, subject, server, tool):
        return target(tool, "tool") in self.tools(tenant, subject, server)


def read_file(filename):
    try:
        return load_toml(filename)
    except (OSError, UnicodeError) as error:
        raise Invalid(f"{filename}: cannot read UTF-8 TOML ({type(error).__name__})") from None


def command(args):
    policy = Policy(read_file(args.policy), lambda: read_file(args.directory))
    caller = args.company, args.subject, args.server
    if args.list:
        print(json.dumps(policy.tools(*caller)))
        return 0
    allowed = policy.allows(*caller, args.tool)
    print("allow" if allowed else "deny")
    return 0 if allowed else 3
