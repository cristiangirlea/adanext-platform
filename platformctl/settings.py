"""The settings schema: a user's config/platform.local.toml, validated against the modules present."""
import re
import urllib.parse

from . import contract
from .common import PROFILES, Invalid, exact_keys

# A DNS name of at least two labels, lowercase, no trailing dot.
DOMAIN = re.compile(r"(?=.{4,200}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
# A full commit hash.
COMMIT = re.compile(r"[0-9a-f]{40}")
# Names that mean a branch or a moving pointer, never a release.
FLOATING = {"HEAD", "latest", "main", "master"}
# The pinned gateway's request duration histogram bounds, in seconds: a latency objective's
# threshold must be one, or no bucket counts the requests within it.
GATEWAY_BOUNDS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 80.0)
# An objective's bounds: below 0.9 the fastest burn-rate alert could never fire (its error ratio
# would pass 1); above 0.9999 the error budget is too small to measure in 14 days.
OBJECTIVE = (0.9, 0.9999)
# The gateway's limits: requests a second and a burst fit the policy's 32-bit fields with room; a
# message between 1 MiB and 32 MiB: the gateway holds each MCP request, and each tool answer sent as
# one JSON reply, in memory whole, so a smaller cap would cut off ordinary tool answers.
RATE = (1, 100_000)
BURST = (0, 1_000_000)
MESSAGE_BYTES = (1_048_576, 33_554_432)
# How recent a sign-in approves a tool marked for approval, in seconds (decision 0021): at least a
# minute, so a user can make the call after signing in; at most an hour.
APPROVAL_MAX_AGE = (60, 3600)


# The cluster's service names, which only the internal issuer may vouch for (decision 0020): the
# platform CA allows the platform's domain and the names under it, so the two must not meet.
SERVICE_DOMAIN = "svc.cluster.local"


def overlaps(a, b):
    """Whether one domain is the other or lies under it."""
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def check(settings, modules_dir, where="settings"):
    """Raise Invalid unless the settings match the schema and name modules that can be enabled."""
    exact_keys(settings, ("profile", "cluster", "source", "slo", "limits", "approval", "modules"), where)
    if settings["profile"] not in PROFILES:
        raise Invalid(f"{where}: profile must be one of {', '.join(PROFILES)}")

    cluster = settings["cluster"]
    if not isinstance(cluster, dict):
        raise Invalid(f"{where}: [cluster] must be a table")
    exact_keys(cluster, ("domain",), f"{where} [cluster]")
    if not isinstance(cluster["domain"], str) or not DOMAIN.fullmatch(cluster["domain"]):
        raise Invalid(f"{where}: cluster.domain must be a lowercase DNS name such as lab.example.invalid")
    if overlaps(cluster["domain"], SERVICE_DOMAIN):
        raise Invalid(f"{where}: cluster.domain must not overlap the cluster's service names ({SERVICE_DOMAIN})")

    check_source(settings["source"], where)
    check_slo(settings["slo"], where)
    check_limits(settings["limits"], where)
    check_approval(settings["approval"], where)

    modules = settings["modules"]
    if not isinstance(modules, dict):
        raise Invalid(f"{where}: [modules] must be a table")
    exact_keys(modules, ("enabled",), f"{where} [modules]")
    enabled = modules["enabled"]
    if not isinstance(enabled, list) or not all(isinstance(m, str) for m in enabled):
        raise Invalid(f"{where}: modules.enabled must be a list of module names")
    if len(set(enabled)) != len(enabled):
        raise Invalid(f"{where}: modules.enabled lists a module twice")
    present = contract.module_names(modules_dir)
    absent = [m for m in enabled if m not in present]
    if absent:
        raise Invalid(f"{where}: modules.enabled names {', '.join(absent)}, which is not in {modules_dir}")
    for m in enabled:
        spec = contract.load(modules_dir, m)
        lacking = [n for n in spec["needs"] if n not in enabled]
        if lacking:
            raise Invalid(f"{where}: module {m} needs {', '.join(lacking)}, which is not enabled")
        if settings["profile"] not in spec["profiles"]:
            raise Invalid(f"{where}: module {m} has no {settings['profile']} profile")


def check_source(source, where):
    """The repository Flux installs the modules from, pinned: never a branch."""
    if not isinstance(source, dict):
        raise Invalid(f"{where}: [source] must be a table")
    exact_keys(source, ("url", "ref"), f"{where} [source]")
    url, ref = source["url"], source["ref"]
    if not isinstance(url, str) or not good_url(url):
        raise Invalid(f"{where}: source.url must be an https URL of the repository, without credentials, "
                      "such as https://git.example.invalid/adanext-platform.git")
    if not isinstance(ref, str):
        raise Invalid(f"{where}: source.ref must be a tag or a full commit hash")
    if COMMIT.fullmatch(ref):
        return
    if re.fullmatch(r"[0-9a-f]{7,39}", ref):
        raise Invalid(f"{where}: source.ref {ref} looks like a short commit hash; give all 40 characters")
    if ref in FLOATING or ref.startswith("refs/"):
        raise Invalid(f"{where}: source.ref {ref} names a branch or a moving pointer; a branch is never "
                      "followed: name a release tag (such as v0.1.0) or a full commit hash")
    if not good_tag(ref):
        raise Invalid(f"{where}: source.ref must be a tag name git accepts, in printable ASCII (such as v0.1.0), "
                      "or a full commit hash")


def check_slo(slo, where):
    """The gateway's service-level objectives: two shares of requests, and a latency threshold that
    is one of the gateway's histogram bounds."""
    if not isinstance(slo, dict):
        raise Invalid(f"{where}: [slo] must be a table")
    exact_keys(slo, ("availability", "latency_seconds", "latency"), f"{where} [slo]")
    low, high = OBJECTIVE
    for key in ("availability", "latency"):
        value = slo[key]
        if not isinstance(value, float) or not low <= value <= high:
            raise Invalid(f"{where}: slo.{key} must be a share between {low} and {high}, such as 0.995")
    seconds = slo["latency_seconds"]
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or float(seconds) not in GATEWAY_BOUNDS:
        raise Invalid(f"{where}: slo.latency_seconds must be one of the gateway's histogram bounds: "
                      + ", ".join(f"{b:g}" for b in GATEWAY_BOUNDS))


def check_limits(limits, where):
    """The gateway's limits: each user's and each company's requests a second with a burst on top,
    and the largest MCP message. A company may not be held tighter than one of its users."""
    if not isinstance(limits, dict):
        raise Invalid(f"{where}: [limits] must be a table")
    exact_keys(limits, ("user_requests_per_second", "user_burst", "company_requests_per_second",
                        "company_burst", "message_bytes"), f"{where} [limits]")

    def whole(key, bounds, example):
        value = limits[key]
        low, high = bounds
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise Invalid(f"{where}: limits.{key} must be a whole number from {low} to {high}, such as {example}")

    whole("user_requests_per_second", RATE, 5)
    whole("user_burst", BURST, 50)
    whole("company_requests_per_second", RATE, 100)
    whole("company_burst", BURST, 500)
    whole("message_bytes", MESSAGE_BYTES, 2_097_152)
    for kind in ("requests_per_second", "burst"):
        if limits[f"company_{kind}"] < limits[f"user_{kind}"]:
            raise Invalid(f"{where}: limits.company_{kind} must be at least limits.user_{kind}: "
                          "a company's limit covers all its users")


def check_approval(approval, where):
    """How recent a sign-in must be for a call to a tool marked for approval."""
    if not isinstance(approval, dict):
        raise Invalid(f"{where}: [approval] must be a table")
    exact_keys(approval, ("max_age",), f"{where} [approval]")
    value = approval["max_age"]
    low, high = APPROVAL_MAX_AGE
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Invalid(f"{where}: approval.max_age must be a whole number of seconds from {low} to {high}, such as 300")


def good_url(url):
    """https, a host, an optional valid port, a path, and no credentials, query or fragment."""
    if not printable_ascii(url) or "?" in url or "#" in url:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port  # raises for a port outside 0-65535
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.username is None and port != 0
            and re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", parts.hostname or "") is not None
            and re.fullmatch(r"/[A-Za-z0-9._~/-]+", parts.path) is not None and parts.path.strip("/") != "")


def good_tag(ref):
    """Git's rules for a tag name (git check-ref-format), in printable ASCII, at most 128 characters."""
    if not 0 < len(ref) <= 128 or ref.endswith((".", "/")) or ref.startswith("/") or ref == "@":
        return False
    if ".." in ref or "@{" in ref or "//" in ref:
        return False
    if not printable_ascii(ref) or any(c in "~^:?*[\\" for c in ref):
        return False
    return all(not p.startswith(".") and not p.endswith(".lock") for p in ref.split("/"))


def printable_ascii(text):
    """No spaces, control or non-ASCII characters: what the rendered YAML and Flux's own parsers
    both read the same way."""
    return all(0x21 <= ord(c) <= 0x7e for c in text)
