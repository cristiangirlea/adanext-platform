"""Protect flat, owner-controlled state before reading any control or credential file."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from platformctl.common import Invalid
from platformctl.workstation import MAX_BYTES
from .config import BINARY, PINS, configuration, read_profile, require_platform


def check_posix(path, info, ancestor=False):
    if stat.S_ISLNK(info.st_mode):
        raise Invalid(f"{path} - uid {info.st_uid} - symbolic link")
    if info.st_uid not in (os.geteuid(), 0):
        raise Invalid(f"{path} - uid {info.st_uid} - owner")
    if ancestor:
        if not stat.S_ISDIR(info.st_mode):
            raise Invalid(f"{path} - uid {info.st_uid} - expected parent directory")
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise Invalid(f"{path} - group {info.st_gid} or others - write/delete children")
    elif info.st_mode & 0o077:
        raise Invalid(f"{path} - group {info.st_gid} or others - access mode {info.st_mode & 0o077:o}")


def account():
    return os.getlogin() if os.name == "nt" else f"uid {os.geteuid()}"


def accessible(path, operation):
    try:
        return operation()
    except PermissionError:
        raise Invalid(f"{path} - {account()} - cannot inspect permissions") from None


def check_checkout(path):
    if not os.access(path, os.X_OK):
        raise Invalid(f"{path} - {account()} - cannot inspect permissions")
    if accessible(path, (path / ".git").exists):
        raise Invalid(f"{path} - {account()} - do not use a checkout for state")


def require_local_path(folder):
    if not folder.is_absolute() or not folder.name or ".." in folder.parts:
        raise Invalid("use an absolute, non-root state path without parent traversal")
    if os.name == "nt":
        if not re.fullmatch(r"[a-zA-Z]:", folder.drive) or any(
                ":" in part or part.endswith((" ", ".")) for part in folder.parts[1:]):
            raise Invalid("use a plain local Windows state directory")


def checked(folder, *, create=False):
    require_platform()
    require_local_path(folder)
    if os.name == "nt":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File",
                                 Path(__file__).with_name("check-state.ps1"), "-Folder", folder,
                                 *(["-Create"] if create else [])],
                                capture_output=True, timeout=30)
        if result.returncode:
            reason = result.stdout.decode("utf-8", errors="replace").strip()
            raise Invalid(reason or f"{folder} - current user - cannot verify owner and access rights")
    else:
        for parent in reversed(folder.parents):
            check_posix(parent, accessible(parent, parent.lstat), True)
            check_checkout(parent)
        if create:
            accessible(folder.parent, lambda: folder.mkdir(mode=0o700, exist_ok=True))
        check_posix(folder, accessible(folder, folder.lstat))
        check_checkout(folder)
    if not accessible(folder, folder.is_dir):
        raise Invalid(f"{folder} - {account()} - expected a state directory")
    children = accessible(folder, lambda: list(folder.iterdir()))
    for child in children:
        try:
            info = accessible(child, child.lstat)
        except FileNotFoundError:
            continue  # Concurrent atomic replacement of a status file.
        if os.name != "nt":
            check_posix(child, info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Invalid(f"{child} - {account()} - require a regular private file without links")
    return folder


def retry_sharing(operation):
    # Windows readers may briefly hold a file without delete sharing.
    for attempt in range(11):
        try:
            return operation()
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 10:
                raise
            time.sleep(0.025)


def put(path, data):
    """Atomic replacement. Never truncate a file another reader may still hold."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        retry_sharing(lambda: os.replace(name, path))
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def locked(folder, *, control=False, startup=False, publication=False):
    lock = "status.lock" if publication else "control.lock" if control else "service.lock"
    with open(folder / lock, "a+b", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        # A concurrent status probe briefly acquires this same lock when stopped.
        retries = 10 if startup or publication else 0
        for attempt in range(retries + 1):
            try:
                if os.name == "nt":
                    import msvcrt
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if attempt < retries:
                    time.sleep(0.025)
                    continue
                if publication:
                    raise Invalid("service is starting or stopping, retry shortly") from None
                if control:
                    raise Invalid("another control request is pending") from None
                raise Invalid("service is running or state is in use") from None
        yield


def verify(binary):
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != PINS[sys.platform]:
            raise Invalid("supply the pinned agentgateway v1.8.1 release binary for this platform")


def read_profile_file(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    return data, read_profile(data)


def credential(path):
    try:
        with path.open("rb") as stream:
            data = stream.read(65)
    except (PermissionError, FileNotFoundError):
        raise Invalid(f"{path} - {account()} - cannot read credential") from None
    if not re.fullmatch(rb"[0-9a-f]{64}", data):
        raise Invalid(f"{path} - {account()} - invalid credential file")
    return data


def prepare(folder):
    _, services = read_profile_file(folder / "profile.toml")
    client = credential(folder / "client.key")
    for name in services:
        credential(folder / f"{name}.token")
    config = configuration(services, hashlib.sha256(client).hexdigest())
    put(folder / "gateway.json", json.dumps(config).encode("utf-8"))
    return services


def install(folder, profile, binary, *, client=None, tokens=None):
    data, services = read_profile_file(profile)
    verify(binary)
    checked(folder, create=True)
    # A rejected destination must not even acquire a new lock file.
    if any(p.name != "service.lock" for p in folder.iterdir()):
        raise Invalid("install into an empty protected folder")
    with locked(folder):
        if any(p.name != "service.lock" for p in folder.iterdir()):
            raise Invalid("install into an empty protected folder")
        with binary.open("rb") as source, open(folder / BINARY, "xb",
                                               opener=lambda p, f: os.open(p, f, 0o700)) as dest:
            shutil.copyfileobj(source, dest)
        verify(folder / BINARY)
        put(folder / "profile.toml", data)
        for name in services:
            put(folder / f"{name}.token", tokens[name] if tokens else secrets.token_hex(32).encode())
        put(folder / "client.key", client if client else secrets.token_hex(32).encode())
        prepare(folder)
        checked(folder)


def check_separation(source, destination):
    # Compare existing directories by identity too. An alternate spelling
    # (including a leading // on Linux) must not put state inside itself.
    require_local_path(destination)
    reason = "choose a separate destination outside the old state"
    if source == destination or source in destination.parents or destination in source.parents:
        raise Invalid(reason)
    original = accessible(source, source.stat)
    for path in (*reversed(destination.parents), destination):
        try:
            info = accessible(path, path.lstat)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Invalid(f"{path} - {account()} - symbolic link or reparse point")
        if os.path.samestat(original, info):
            raise Invalid(reason)
    if any(os.path.samestat(info, accessible(p, p.stat)) for p in source.parents):
        raise Invalid(reason)


def migrate(source, destination):
    checked(source)
    if not (source / "profile.toml").is_file():
        raise Invalid("no installation in this folder")
    check_separation(source, destination)
    # Match the controller's lock order. A successful stop can release the
    # service lock before the requesting process has received its reply.
    with locked(source, control=True), locked(source, publication=True), locked(source):
        _, services = read_profile_file(source / "profile.toml")
        fixed = {BINARY, "profile.toml", "gateway.json", "client.key", "service.log", "status.json"}
        expected = fixed | {f"{name}.token" for name in services}
        old = {p.name for p in source.iterdir()} - {"service.lock", "control.lock", "status.lock"}
        if old - expected:
            raise Invalid("unexpected files in source state, inspect it before migration")
        client = credential(source / "client.key")
        tokens = {name: credential(source / f"{name}.token") for name in services}
        install(destination, source / "profile.toml", source / BINARY, client=client, tokens=tokens)
        if (credential(destination / "client.key") != client
                or any(credential(destination / f"{name}.token") != token for name, token in tokens.items())):
            raise Invalid("destination verification failed, source retained")
        if "service.log" in old:
            put(destination / "service.log", (source / "service.log").read_bytes())
        # From here the destination is authoritative even if an open file
        # prevents removal of some of the old installation.
        cleanup = (f"{destination} - verified installation ready to use, "
                   f"cleanup incomplete at {source} - {account()} - cannot remove old state")
        try:
            for name in sorted(old):
                (source / name).unlink()
        except OSError:
            raise Invalid(cleanup) from None
    try:
        (source / "service.lock").unlink()
        (source / "status.lock").unlink()
        (source / "control.lock").unlink()
        source.rmdir()
    except OSError:
        raise Invalid(cleanup) from None
