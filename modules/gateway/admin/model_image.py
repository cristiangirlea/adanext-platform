"""Prepare a narrow, reproducible build context for the local model service."""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import sys
import tarfile
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[3]
ADMIN = Path("modules/gateway/admin")
RECIPE = ADMIN / "model-image"
MODULES = ("admission", "identity", "keys", "quota", "route", "service", "store", "stream", "trace", "verifier")
HELPERS = ("__init__", "common", "permissions", "registry")
PACKAGES = {"cffi", "cryptography", "pycparser", "pyjwt"}
PIN = re.compile(r"([a-z]+)==([0-9]+(?:\.[0-9]+)+) --hash=sha256:([a-f0-9]{64})")


def read_file(root, relative):
    path = root / relative
    if not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1:
        raise ValueError("expected a regular file in the input directory")
    return path.read_bytes()


def dependencies(wheels, lock):
    missing = PACKAGES.copy()
    for line in lock.decode("ascii").splitlines():
        match = PIN.fullmatch(line)
        if not match or match[1] not in missing:
            raise ValueError("expected one hashed pin per package")
        package, version, digest = match.groups()
        missing.remove(package)
        prefix = f"{package}-{version}-"
        candidates = list(wheels.glob(prefix + "*.whl"))
        if len(candidates) != 1:
            raise ValueError(f"expected exactly one wheel for {package}")
        name = candidates[0].name
        if not re.fullmatch(r"[a-z0-9_.-]+\.whl", name):
            raise ValueError("unexpected wheel name")
        data = read_file(wheels, name)
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"incorrect wheel for {package}")
        yield "wheels/" + name, data
    if missing:
        raise ValueError("incomplete dependency lock")


def context(root, wheels):
    root, wheels = root.resolve(), wheels.resolve()
    lock = read_file(root, RECIPE / "requirements.txt")
    files = {"Dockerfile": read_file(root, RECIPE / "Dockerfile"), "requirements.txt": lock}
    files.update(dependencies(wheels, lock))
    for module in MODULES:
        path = ADMIN / f"model_{module}.py"
        files["runtime/" + path.as_posix()] = read_file(root, path)
    for helper in HELPERS:
        path = Path("platformctl", helper + ".py")
        files["runtime/" + path.as_posix()] = read_file(root, path)
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in sorted(files.items()):
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, BytesIO(data))
    return buffer.getvalue()


def main():
    if len(sys.argv) != 3:
        print("usage: python -m modules.gateway.admin.model_image WHEELS CONTEXT.tar", file=sys.stderr)
        return 2
    published = False
    try:
        data = context(ROOT, Path(sys.argv[1]))
        destination = Path(sys.argv[2])
        # Publish only a closed archive. Creating the link never replaces an existing file.
        with TemporaryDirectory(dir=destination.parent) as folder:
            staging = Path(folder, "context.tar")
            staging.write_bytes(data)
            os.link(staging, destination)
            published = True
    except ValueError as error:
        print(f"Invalid model image inputs: {error}", file=sys.stderr)
        return 1
    except OSError:
        if not published:
            print("Check inputs and use a new archive path on a writable filesystem with hard links.", file=sys.stderr)
            return 1
        print("Archive created. Temporary directory cleanup failed.", file=sys.stderr)
    print(sha256(data).hexdigest())
    return 0


if __name__ == "__main__":
    sys.exit(main())
