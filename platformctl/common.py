"""What every part of platformctl shares: the error type, TOML loading and the default paths."""
import os
import tomllib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SETTINGS = os.path.join(ROOT, "config", "platform.local.toml")
DEFAULT_MODULES = os.path.join(ROOT, "modules")
PROFILES = ("local", "cloud")


class Invalid(Exception):
    """Settings or a module that break the contract; the message says what to fix."""


def load_toml(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        raise Invalid(f"{path}: not found") from None
    except tomllib.TOMLDecodeError as e:
        raise Invalid(f"{path}: not valid TOML: {e}") from None


def exact_keys(table, keys, where):
    """Every key is required and no other is allowed, so a typo never passes quietly."""
    unknown = sorted(set(table) - set(keys))
    if unknown:
        raise Invalid(f"{where}: unknown setting {', '.join(unknown)}")
    missing = sorted(set(keys) - set(table))
    if missing:
        raise Invalid(f"{where}: missing setting {', '.join(missing)}")
