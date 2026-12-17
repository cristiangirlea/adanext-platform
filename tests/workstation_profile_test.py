"""The offline HTTP preview and the isolated workstation runner use one profile."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from modules.gateway.tests import workstation as runner, workstation_probe as probe
from platformctl import workstation
from platformctl.common import Invalid


SAMPLE = b"""service = "warehouse-2"
gateway = 28400
backend = 28401
admin = 28402
metrics = 28403
readiness = 28404
"""
EXPECTED = {
    "service": "warehouse-2",
    "transport": "streamable-http",
    "client_url": "http://127.0.0.1:28400/warehouse-2/mcp",
    "backend_url": "http://127.0.0.1:28401/mcp",
    "listeners": {"admin": "127.0.0.1:28402", "metrics": "127.0.0.1:28403",
                  "readiness": "127.0.0.1:28404"},
}


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()), "sample profile.toml")
        self.path.write_bytes(SAMPLE)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-EB", "-m", "platformctl", "workstation", *args],
                              capture_output=True, text=True, timeout=15)

    def test_preview_and_isolated_configuration_agree(self):
        result = self.cli(self.path)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, json.dumps(EXPECTED, sort_keys=True, indent=2) + "\n")
        self.path.write_bytes(b"\n".join(reversed(SAMPLE.splitlines())))
        self.assertEqual(self.cli(self.path).stdout, result.stdout)
        profile = workstation.load(self.path)
        self.assertEqual(profile, EXPECTED)
        config = runner.configuration("a" * 64, profile)
        self.assertEqual(config["config"], {"adminAddr": "127.0.0.1:28402", "statsAddr": "127.0.0.1:28403",
                                            "readinessAddr": "127.0.0.1:28404", "enableIpv6": False})
        self.assertEqual(config["gateways"], {"default": {"bindAddress": "127.0.0.1", "port": 28400}})
        route, = config["routes"]
        self.assertEqual(route["name"], "warehouse-2")
        self.assertEqual(route["matches"], [{"path": {"exact": "/warehouse-2/mcp"}}])
        self.assertEqual(route["backends"][0]["mcp"]["targets"], [
            {"name": "warehouse-2", "mcp": {"host": EXPECTED["backend_url"]}}])

    def test_runner_supplies_the_preview_to_both_containers(self):
        with patch.object(runner, "create", side_effect=["gateway", "client"]) as create, \
                patch.object(runner, "docker", side_effect=[b"", b"passed", b"exited:0"]), \
                patch.object(runner, "cleanup"), redirect_stdout(io.StringIO()):
            self.assertEqual(runner.main([str(self.path)]), 0)
        gateway, client = create.call_args_list
        self.assertEqual(json.loads(client.args[-1]), EXPECTED)
        config = json.loads(gateway.args[-1])
        self.assertEqual(config["gateways"]["default"]["port"], 28400)
        self.assertEqual(config["routes"][0]["policies"]["apiKey"]["mode"], "strict")

    def test_probe_uses_the_selected_five_ports_and_route(self):
        with patch.object(probe.Path, "iterdir", return_value=[Path("lo")]), \
                patch.object(probe, "inventory") as inventory, \
                patch.object(probe, "listeners", return_value=set(range(28400, 28405))) as listeners, \
                patch.object(probe, "exercise") as exercise:
            probe.run("a" * 64, EXPECTED)
            inventory.assert_called_once_with(28401)
            self.assertEqual(listeners.call_count, 2)
            endpoint = exercise.call_args.args[2]
            self.assertEqual(endpoint.geturl(), EXPECTED["client_url"])
        with patch.object(probe, "HTTPConnection") as factory:
            connection = factory.return_value
            connection.getresponse.return_value.__enter__.return_value.status = 503
            with self.assertRaisesRegex(probe.Failure, "initialize"):
                probe.Client("test", endpoint).initialize()
            factory.assert_called_once_with("127.0.0.1", 28400, timeout=4)
            self.assertEqual(connection.request.call_args.args[:2], ("POST", "/warehouse-2/mcp"))

    def test_port_types_range_and_collisions(self):
        settings = dict(runner.SAMPLE, admin=1024, readiness=65535)
        self.assertEqual(workstation.preview(settings)["listeners"]["readiness"], "127.0.0.1:65535")
        for field in workstation.PORTS:
            for value in (True, "1024", 1024.0, [], 0, 1023, 65536):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(Invalid, field + " must"):
                    workstation.preview(dict(settings, **{field: value}))
            for other in workstation.PORTS:
                if field != other:
                    with self.assertRaisesRegex(Invalid, "five distinct ports"):
                        workstation.preview(dict(settings, **{field: settings[other]}))

    def test_service_is_a_single_short_route_label(self):
        for name in ("a", "s" * 32, "s-2"):
            self.assertEqual(workstation.preview(dict(runner.SAMPLE, service=name))["service"], name)
        for name in (7, "", "-s", "s-", "s" * 33, "Upper", "é", "two words", "a/b", "1st", "a\n"):
            with self.subTest(name=name), self.assertRaisesRegex(Invalid, "service must"):
                workstation.preview(dict(runner.SAMPLE, service=name))

    def test_bad_input_never_starts_docker_or_echoes_values(self):
        for data, reason in (
                (None, "path and read permissions"),
                (b"", "provide exactly"),
                (SAMPLE + b'private_setting = "private"', "provide exactly"),
                (SAMPLE.replace(b"warehouse-2", b"private name"), "service must"),
                (SAMPLE.replace(b"28401", b"28400"), "five distinct ports"),
                (SAMPLE.replace(b"28403", b"false"), "metrics must"),
                (SAMPLE + b"backend = 28405", "valid UTF-8 TOML"),
                (b'private = "', "valid UTF-8 TOML"),
                (b"\xff", "valid UTF-8 TOML"),
                (b" " * (workstation.MAX_BYTES + 1), "16 KiB")):
            with self.subTest(reason=reason):
                if data is None:
                    self.path.unlink()
                else:
                    self.path.write_bytes(data)
                result = self.cli(self.path)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assertIn(reason, result.stderr)
                self.assertNotIn("private", result.stderr)
                self.reject_runner([str(self.path)], reason)

    def reject_runner(self, args, reason):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(runner, "docker") as docker, redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(runner.main(args), 1)
        docker.assert_not_called()
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertIn(reason, err.getvalue())
        self.assertNotIn("private", err.getvalue())

    def test_argument_errors(self):
        for args in ([], [str(self.path), "private"], ["--private"]):
            result = self.cli(*args)
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertEqual(result.stderr, "error: workstation requires one profile file\n")
            self.assertNotIn("private", result.stderr)
            if args:
                self.reject_runner(args, "one profile file")
