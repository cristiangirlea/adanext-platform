"""Exercise the local image context CLI with a temporary checkout and fixture wheels."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from modules.gateway.admin import model_image
from support import ROOT


ADMIN = Path("modules/gateway/admin")
RECIPE = ADMIN / "model-image"
PACKAGES = ("cffi", "cryptography", "pycparser", "pyjwt")
RUNTIME = {
    "platformctl/" + name + ".py" for name in ("__init__", "common", "permissions", "registry")
} | {
    "modules/gateway/admin/model_" + name + ".py"
    for name in ("admission", "identity", "keys", "quota", "route", "service", "store", "stream", "trace", "verifier")
}


class ModelImageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "local checkout"
        (self.root / RECIPE).mkdir(parents=True)
        (self.root / "platformctl").mkdir()
        for name in [*RUNTIME, ADMIN / "model_image.py", RECIPE / "Dockerfile"]:
            shutil.copyfile(Path(ROOT, name), self.root / name)
        self.wheels = self.root / "local wheels"
        self.wheels.mkdir()
        self.output = self.root / "image context.tar"
        self.lock = self.root / RECIPE / "requirements.txt"
        self.pins = []
        for name in PACKAGES:
            data = name.encode()
            self.wheel(name).write_bytes(data)
            self.pins.append(f"{name}==1.0 --hash=sha256:{sha256(data).hexdigest()}\n")
        self.lock.write_text("".join(self.pins), encoding="ascii")

    def wheel(self, name):
        return self.wheels / f"{name}-1.0-py3-none-any.whl"

    def cli(self, *args):
        return subprocess.run([sys.executable, "-EB", "-m", "modules.gateway.admin.model_image", *args],
                              cwd=self.root, capture_output=True, text=True, timeout=30)

    def test_only_required_inputs_with_reproducible_metadata(self):
        for name in [ADMIN / "other.py", RECIPE / "settings.toml", "platformctl/local.py",
                     self.wheels / "unused.whl"]:
            (self.root / name).write_text("private fixture", encoding="ascii")
        result = self.cli(self.wheels, self.output)
        self.assertEqual(result.returncode, 0, result.stderr)
        first = self.output.read_bytes()
        self.assertEqual(result.stdout.strip(), sha256(first).hexdigest())
        self.assertNotIn(b"private fixture", first)
        expected = {"runtime/" + name for name in RUNTIME} | {"Dockerfile", "requirements.txt"}
        expected.update("wheels/" + self.wheel(name).name for name in PACKAGES)
        with tarfile.open(self.output) as archive:
            self.assertEqual(archive.getnames(), sorted(expected))
            for member in archive:
                self.assertTrue(member.isfile())
                self.assertEqual((member.uid, member.gid, member.mtime, member.mode), (0, 0, 0, 0o644))
                if member.name.startswith("runtime/"):
                    path = self.root / member.name.removeprefix("runtime/")
                elif member.name.startswith("wheels/"):
                    path = self.wheels / member.name.removeprefix("wheels/")
                else:
                    path = self.root / RECIPE / member.name
                self.assertEqual(archive.extractfile(member).read(), path.read_bytes())
        self.wheel("cffi").touch()
        second = self.root / "second.tar"
        self.assertEqual(self.cli(self.wheels, second).returncode, 0)
        self.assertEqual(second.read_bytes(), first)

    def refusal(self):
        result = self.cli(self.wheels, self.output)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.output.exists())

    def test_refuse_missing_altered_or_ambiguous_wheel(self):
        wheel = self.wheel("cffi")
        wheel.unlink()
        self.refusal()
        wheel.write_bytes(b"changed")
        self.refusal()
        wheel.write_bytes(b"cffi")
        (self.wheels / "cffi-1.0-second.whl").write_bytes(b"cffi")
        self.refusal()

    def test_refuse_missing_source_or_inconsistent_lock(self):
        for pins in [self.pins[:-1], self.pins * 2, ["invalid\n"], [*self.pins, "unexpected\n"]]:
            self.lock.write_text("".join(pins), encoding="ascii")
            self.refusal()
        self.lock.write_text("".join(self.pins), encoding="ascii")
        (self.root / ADMIN / "model_store.py").unlink()
        self.refusal()

    def test_refuse_linked_source_or_wheel(self):
        for path in [self.root / ADMIN / "model_route.py", self.wheel("cryptography")]:
            original = path.rename(self.root / "original")
            path.hardlink_to(original)
            self.refusal()
            path.unlink()
            if os.name != "nt":
                # Windows does not grant symlink creation to ordinary accounts by default.
                path.symlink_to(original)
                self.refusal()
                path.unlink()
            original.rename(path)

    def test_incomplete_write_leaves_no_archive_and_retry_succeeds(self):
        write = Path.write_bytes

        def interrupted(path, data):
            write(path, data[:10])
            raise OSError("fixture out of space")

        before = set(self.root.iterdir())
        output, errors = StringIO(), StringIO()
        with patch.object(model_image, "ROOT", self.root), \
                patch.object(sys, "argv", ["model_image", str(self.wheels), str(self.output)]), \
                patch.object(Path, "write_bytes", interrupted), redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(model_image.main(), 1)
        self.assertIn("new archive path", errors.getvalue())
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual(self.cli(self.wheels, self.output).returncode, 0)
        self.assertTrue(tarfile.is_tarfile(self.output))

    def test_cleanup_warning_after_successful_publication(self):
        cleanup = tempfile.TemporaryDirectory.cleanup

        def failed_cleanup(directory):
            cleanup(directory)
            raise OSError("fixture cleanup error")

        output, errors = StringIO(), StringIO()
        with patch.object(model_image, "ROOT", self.root), \
                patch.object(sys, "argv", ["model_image", str(self.wheels), str(self.output)]), \
                patch.object(tempfile.TemporaryDirectory, "cleanup", failed_cleanup), \
                redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(model_image.main(), 0)
        self.assertIn("Archive created", errors.getvalue())
        self.assertIn("cleanup failed", errors.getvalue())
        self.assertTrue(tarfile.is_tarfile(self.output))
        self.assertEqual(output.getvalue().strip(), sha256(self.output.read_bytes()).hexdigest())

    def test_usage_and_no_replacement(self):
        self.assertEqual(self.cli().returncode, 2)
        self.output.write_bytes(b"existing")
        self.assertEqual(self.cli(self.wheels, self.output).returncode, 1)
        self.assertEqual(self.output.read_bytes(), b"existing")
