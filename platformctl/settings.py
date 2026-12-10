"""The settings schema: a user's config/platform.local.toml, validated against the modules present."""
import re

from . import contract
from .common import PROFILES, Invalid, exact_keys

# A DNS name of at least two labels, lowercase, no trailing dot.
DOMAIN = re.compile(r"(?=.{4,200}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?")


def check(settings, modules_dir, where="settings"):
    """Raise Invalid unless the settings match the schema and name modules that can be enabled."""
    exact_keys(settings, ("profile", "cluster", "modules"), where)
    if settings["profile"] not in PROFILES:
        raise Invalid(f"{where}: profile must be one of {', '.join(PROFILES)}")

    cluster = settings["cluster"]
    if not isinstance(cluster, dict):
        raise Invalid(f"{where}: [cluster] must be a table")
    exact_keys(cluster, ("domain",), f"{where} [cluster]")
    if not isinstance(cluster["domain"], str) or not DOMAIN.fullmatch(cluster["domain"]):
        raise Invalid(f"{where}: cluster.domain must be a lowercase DNS name such as lab.example.invalid")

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
