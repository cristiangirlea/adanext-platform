"""Standalone transport conversion with synthetic registrations and no installed client."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from platformctl import transport
from platformctl.__main__ import main


PROFILE = b"""service = "warehouse-2"
gateway = 28400
backend = 28401
admin = 28402
metrics = 28403
readiness = 28404
"""
URL = "http://127.0.0.1:28400/warehouse-2/mcp"
TOML = b"""# keep these exact bytes for restoration
[mcp_servers.warehouse-2]
command = "sample-inventory"
args = ["serve", "--stdio"]
enabled = true
required = false
startup_timeout_sec = 10
tool_timeout_sec = 600
enabled_tools = ["lookup", "item.read"]
disabled_tools = ["remove"]
default_tools_approval_mode = "prompt"

[mcp_servers.warehouse-2.tools."item.read"]
approval_mode = "prompt"
output_token_limit = 2048
[mcp_servers.warehouse-2.tools.lookup]
approval_mode = "writes"
"""
JSON = b'{"mcpServers":{"warehouse-2":{"type":"stdio","command":"sample-inventory","args":[]}}}\r\n'


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.root / "sample profile.toml"
        self.profile.write_bytes(PROFILE)
        self.files("toml", TOML)

    def files(self, kind, raw):
        self.original = self.root / f"stdio.{kind}"
        self.current = self.root / f"http.{kind}"
        self.restored = self.root / f"restored.{kind}"
        self.original.write_bytes(raw)

    def forward(self):
        return ["http", self.profile, self.original, "--out", self.current]

    def reverse(self, digest):
        return ["stdio", self.profile, self.original, "--http", self.current, "--receipt", digest,
                "--out", self.restored]

    def invoke(self, args, error=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(subprocess, "Popen") as process:
            try:
                code = main(["transport", *map(str, args)])
            except SystemExit as error_exit:
                code = error_exit.code
            process.assert_not_called()
        if error is None:
            self.assertEqual((code, err.getvalue()), (0, ""))
        else:
            self.assertEqual((code, out.getvalue()), (1, ""))
            self.assertEqual(len(err.getvalue().splitlines()), 1)
            self.assertIn(error, err.getvalue())
            self.assertNotIn("sample-inventory", err.getvalue())
        return out.getvalue().strip()

    def test_both_formats_round_trip_through_real_cli(self):
        def cli(args):
            proc = subprocess.run([sys.executable, "-EB", "-m", "platformctl", "transport", *args],
                                  capture_output=True, timeout=15)
            self.assertEqual((proc.returncode, proc.stderr), (0, b""))
            return proc.stdout.decode().strip()

        for kind, raw in (("json", JSON), ("toml", TOML.replace(b"\n", b"\r\n"))):
            with self.subTest(kind=kind):
                self.files(kind, raw)
                digest = cli(self.forward())
                self.assertRegex(digest, r"^[0-9a-f]{64}$")
                self.assertEqual(self.original.read_bytes(), raw)
                candidate = self.current.read_bytes()
                if kind == "json":
                    self.assertEqual(json.loads(candidate), {"mcpServers": {"warehouse-2": {
                        "type": "http", "url": URL}}})
                else:
                    expected = tomllib.loads(raw.decode())
                    entry = expected["mcp_servers"]["warehouse-2"]
                    del entry["command"], entry["args"]
                    entry["url"] = URL
                    self.assertEqual(tomllib.loads(candidate.decode()), expected)
                self.assertEqual(cli(self.reverse(digest)), "")
                self.assertEqual(self.restored.read_bytes(), raw)
                self.assertEqual(self.current.read_bytes(), candidate)
                self.assertEqual(self.original.read_bytes(), raw)

    def test_bom_unicode_paths_and_file_permissions(self):
        for kind, raw in (("json", JSON), ("toml", TOML)):
            with self.subTest(kind=kind):
                original = b"\xef\xbb\xbf" + raw.replace(b"sample-inventory", "exemplu știință".encode())
                self.files(kind, original)
                self.current = self.root / f"conexiune nouă.{kind}"
                self.restored = self.root / f"copie locală.{kind}"
                digest = self.invoke(self.forward())
                self.assertFalse(self.current.read_bytes().startswith(b"\xef\xbb\xbf"))
                self.invoke(self.reverse(digest))
                self.assertEqual(self.restored.read_bytes(), original)
                if os.name == "posix":
                    for path in (self.current, self.restored):
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_minimal_registration_and_stable_receipt(self):
        self.files("json", b'{"mcpServers":{"warehouse-2":{"command":"sample-inventory"}}}')
        digest = self.invoke(self.forward())
        second = self.root / "second.json"
        self.assertEqual(self.invoke(self.forward()[:-1] + [second]), digest)
        self.assertEqual(self.current.read_bytes(), second.read_bytes())

    def test_intervening_edits_refuse_restore(self):
        digest = self.invoke(self.forward())
        for path, data in ((self.original, TOML.replace(b'"serve"', b'"run"')),
                           (self.profile, PROFILE + b"\n"),
                           (self.current, self.current.read_bytes() + b"\n")):
            before = path.read_bytes()
            path.write_bytes(data)
            self.invoke(self.reverse(digest), "conversion receipt")
            self.assertFalse(self.restored.exists())
            self.assertEqual(path.read_bytes(), data)
            path.write_bytes(before)
        self.invoke(self.reverse("not-the-receipt"), "conversion receipt")
        self.assertFalse(self.restored.exists())

    def test_windows_and_unix_line_endings_are_significant(self):
        digest = self.invoke(self.forward())
        self.original.write_bytes(TOML.replace(b"\n", b"\r\n"))
        self.invoke(self.reverse(digest), "conversion receipt")
        self.assertFalse(self.restored.exists())

    def test_cleanup_error_after_publication_keeps_receipt_and_reports_outcome(self):
        cleanup = tempfile.TemporaryDirectory.__exit__

        def report_failure(folder, *args):
            cleanup(folder, *args)
            raise OSError("sample-inventory")

        def published(args):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(tempfile.TemporaryDirectory, "__exit__", report_failure), \
                    redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(["transport", *map(str, args)]), 0)
            self.assertEqual(err.getvalue(), "warning: output published, check temporary file cleanup\n")
            return out.getvalue().strip()

        digest = published(self.forward())
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(self.original.read_bytes(), TOML)
        self.assertEqual(tomllib.loads(self.current.read_text())["mcp_servers"]["warehouse-2"]["url"], URL)
        self.assertEqual(published(self.reverse(digest)), "")
        self.assertEqual(self.restored.read_bytes(), TOML)

    def test_output_folder_link_is_refused(self):
        actual = self.root / "folder"
        actual.mkdir()
        link = self.root / "linked"
        try:
            link.symlink_to(actual, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi
            _winapi.CreateJunction(str(actual), str(link))
        self.invoke(self.forward()[:-1] + [link / "client.toml"], "without links")
        self.assertEqual(list(actual.iterdir()), [])

    def test_large_valid_input_that_expands_past_limit(self):
        names = ",".join(f'"t{i}"' for i in range(8000))
        data = ('[mcp_servers.warehouse-2]\ncommand="sample"\nenabled_tools=[' + names + ']').encode()
        self.assertLess(len(data), transport.LIMIT)
        self.original.write_bytes(data)
        self.invoke(self.forward(), "cannot represent")
        self.assertFalse(self.current.exists())

    def test_timeout_and_budget_integer_boundaries(self):
        for key in ("startup_timeout_sec", "tool_timeout_sec", "tools.lookup.output_token_limit"):
            for value in (0, 1, 2147483647, 2147483648):
                with self.subTest(key=key, value=value):
                    raw = f'[mcp_servers.warehouse-2]\ncommand="sample"\n{key}={value}\n'.encode()
                    profile = {"service": "warehouse-2", "client_url": URL}
                    if value in (0, 2147483648):
                        with self.assertRaisesRegex(transport.Invalid, "supported TOML"):
                            transport.convert(raw, ".toml", profile)
                    else:
                        converted = transport.convert(raw, ".toml", profile)
                        field = tomllib.loads(converted.decode())["mcp_servers"]["warehouse-2"]
                        for part in key.split("."):
                            field = field[part]
                        self.assertEqual(field, value)

    def test_different_service_and_port(self):
        self.profile.write_bytes(PROFILE.replace(b"warehouse-2", b"stock").replace(b"28400", b"21457"))
        self.files("json", JSON.replace(b"warehouse-2", b"stock"))
        digest = self.invoke(self.forward())
        client = json.loads(self.current.read_bytes())["mcpServers"]["stock"]
        self.assertEqual(client, {"type": "http", "url": "http://127.0.0.1:21457/stock/mcp"})
        self.invoke(self.reverse(digest))
        self.assertEqual(self.restored.read_bytes(), self.original.read_bytes())

    def test_existing_targets_are_unchanged(self):
        self.invoke(self.forward()[:-1] + [self.original], "new output file")
        self.assertEqual(self.original.read_bytes(), TOML)
        digest = self.invoke(self.forward())
        candidate = self.current.read_bytes()
        self.invoke(self.forward(), "new output file")
        self.assertEqual(self.current.read_bytes(), candidate)
        self.restored.write_bytes(b"keep")
        self.invoke(self.reverse(digest), "new output file")
        self.assertEqual(self.restored.read_bytes(), b"keep")

    def test_publication_failures_leave_no_incomplete_outputs(self):
        before = set(self.root.iterdir())
        for target in ("os.link", "Path.open"):
            with self.subTest(target=target), patch("platformctl.transport." + target, side_effect=OSError):
                with self.assertRaisesRegex(transport.Invalid, "writable output directory"):
                    transport.publish(self.current, b"sample")
            self.assertEqual(set(self.root.iterdir()), before)
        self.invoke(self.forward()[:-1] + [self.root / "missing" / "file.toml"], "writable output directory")

    def test_invalid_profiles_files_and_argument_errors(self):
        self.invoke([], "transport arguments")
        self.invoke(["http", "sample-inventory"], "transport arguments")
        self.invoke(self.forward() + ["--out", "sample-inventory"], "exactly once")
        self.invoke(self.reverse("a") + ["--receipt", "b"], "exactly once")
        self.invoke(self.reverse("a") + ["--http", "another.toml"], "exactly once")
        self.invoke(self.forward()[:-1] + [self.root / "client.json"], "same .json or .toml")
        with patch("platformctl.__main__.is_link", return_value=True):
            self.invoke(self.forward(), "without links")
        self.profile.write_bytes(PROFILE.replace(b"28401", b"28400"))
        self.invoke(self.forward(), "distinct ports")
        self.profile.write_bytes(b"x" * 16385)
        self.invoke(self.forward(), "16 KiB")
        self.profile.unlink()
        self.invoke(self.forward(), "regular files")
        self.assertFalse(self.current.exists())

    def test_reject_unsupported_sources_without_echo_or_output(self):
        for kind, raw, reason in (
                ("json", JSON.replace(b'"type":', b'"type":"stdio","type":'), "duplicate JSON"),
                ("json", JSON.replace(b'"args":[]', b'"env":{}'), "only command"),
                ("json", JSON.replace(b'"stdio"', b'"http"'), "only command"),
                ("json", JSON.replace(b'"args":[]', b'"args":[1]'), "string arguments"),
                ("json", b"[]", "exactly one"),
                ("json", b"\xff", "valid UTF-8"),
                ("toml", TOML + b"\n[mcp_servers.other]\n", "exactly one"),
                ("toml", TOML.replace(b"warehouse-2", b"other"), "exactly one"),
                ("toml", TOML.replace(b"sample-inventory", b"  "), "stdio command"),
                ("toml", TOML.replace(b"[mcp_servers.", b"[broken."), "exactly one"),
                ("toml", TOML.replace(b"enabled = true", b"cwd = 'folder'"), "supported TOML"),
                ("toml", TOML.replace(b"enabled = true", b"url = 'other'"), "supported TOML"),
                ("toml", TOML.replace(b"enabled = true", b"enabled = 1"), "supported TOML"),
                ("toml", TOML.replace(b"= 600", b"= 0"), "supported TOML"),
                ("toml", TOML.replace(b'"lookup", "item.read"', b'"lookup", "lookup"'), "supported TOML"),
                ("toml", TOML.replace(b'"writes"', b'"unknown"'), "supported TOML"),
                ("toml", TOML.replace(b'"prompt"', b'"unknown"'), "supported TOML"),
                ("toml", TOML.replace(b"2048", b"true"), "supported TOML"),
                ("toml", TOML.replace(b"item.read", b"item read"), "supported TOML"),
                ("toml", TOML + b"unsupported = true\n", "supported TOML"),
                ("toml", TOML.split(b"\n[mcp_servers.warehouse-2.tools")[0] + b"tools = []", "supported TOML"),
                ("toml", TOML + b"\n[mcp_servers.warehouse-2.tools.empty]", "supported TOML"),
                ("toml", b" " * (transport.LIMIT + 1), "64 KiB"),
                ("toml", b"invalid =", "valid UTF-8")):
            with self.subTest(kind=kind, reason=reason):
                self.files(kind, raw)
                self.invoke(self.forward(), reason)
                self.assertFalse(self.current.exists())
                self.assertEqual(self.original.read_bytes(), raw)

    def test_read_and_render_errors(self):
        with patch.object(Path, "open", side_effect=OSError):
            self.invoke(self.forward(), "read permissions")
        for rendered in (b"", b" " * (transport.LIMIT + 1)):
            with patch.object(transport, "toml_http", return_value=rendered):
                self.invoke(self.forward(), "cannot represent")
            self.assertFalse(self.current.exists())
