"""Offline contracts for the disposable database recovery drill."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from modules.identity.tests import restore, restore_probe as probe


class Fixture:
    """A fake Docker process. Track lifetimes and opaque bytes at the CLI boundary."""
    def __init__(self):
        self.endpoint = "unix:///var/run/docker.sock"
        self.commands = []
        self.probe_status = b"exited:0"
        self.live = {}
        self.creates = []
        self.inputs = []
        self.results = [b"a"*64, b"absent", b"a"*64]
        self.dump = b"PGDMP\x00fixture\n "
        self.restored = None
        self.owner = b"t"
        self.fail = None
        self.fail_cleanup = False

    def __call__(self, command, *, input, capture_output, timeout):
        executable, action, *args = command
        if executable != "docker" or not capture_output or timeout <= 0:
            raise AssertionError("unexpected command")
        if action == "context":
            return subprocess.CompletedProcess(command, 0, self.endpoint.encode()+b"\n", b"")
        host = None
        if action == "--host":
            host, action, *args = args
        self.commands.append((host, action, args))
        value = b""
        if action == "create":
            label = args[args.index("--label")+1]
            if restore.DATABASE in args and self.live:
                raise AssertionError("previous installation still present")
            self.creates.append(args)
            value = ("%064x" % len(self.creates)).encode()
            self.live[label] = value.decode()
        elif action == "ps":
            label = args[-1].removeprefix("label=")
            value = self.live.get(label, "").encode()
        elif action == "rm":
            if not self.fail_cleanup:
                label, = [k for k,v in self.live.items() if v == args[-1]]
                del self.live[label]
        elif action == "start" and "-a" in args:
            value = self.results.pop(0)
        elif action == "inspect":
            value = self.probe_status
            if not self.results:
                # The default changes between the last inspection and cleanup.
                self.endpoint = "unix:///other.sock"
        elif action == "exec":
            if "pg_restore" in args:
                self.restored = input
            elif "pg_dump" in args:
                value = self.dump
            elif "psql" in args and b"pg_tables" in input:
                value = self.owner
            elif restore.SETUP in args:
                self.inputs.append(input)
            elif any("pg_isready" in arg for arg in args):
                value = b"ready"
        failure = self.fail in [action, *args]
        return subprocess.CompletedProcess(command, int(failure), value, b"private diagnostic")


class DrillTest(unittest.TestCase):
    def execute(self, fixture, args=()):
        with patch.object(subprocess, "run", side_effect=fixture), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            result = restore.main(args)
        messages = out.getvalue() + err.getvalue()
        self.assertNotIn("private diagnostic", messages)
        self.assertNotIn("PGDMP", messages)
        for data in fixture.inputs:
            self.assertNotIn(data.splitlines()[0].decode(), messages)
        return result

    def test_round_trip_binary_dump_and_seed_only_the_source(self):
        fixture = Fixture()
        self.assertEqual(self.execute(fixture), 0)
        self.assertEqual(fixture.restored, fixture.dump)
        self.assertFalse(fixture.live)
        self.assertEqual(len(fixture.creates), 9)
        self.assertEqual([len(x.splitlines()) for x in fixture.inputs], [2,1,1])
        self.assertEqual(len({x.splitlines()[0] for x in fixture.inputs}), 3)
        realm = json.loads(fixture.inputs[0].splitlines()[1])["realm"]
        for index, args in enumerate(fixture.creates):
            self.assertIn("--cap-drop", args)
            self.assertIn("no-new-privileges", args)
            self.assertEqual(args[args.index("--pull")+1], "never")
            self.assertEqual(args[args.index("--log-driver")+1], "none")
            self.assertFalse({"--mount", "--volume", "--publish", "-p", "-v"}.intersection(args))
            network = args[args.index("--network")+1]
            if index % 3 == 0:
                self.assertEqual(network, "none")
                self.assertIn(restore.DATABASE, args)
            else:
                self.assertEqual(network, "container:%064x" % (index - index%3 + 1))
            self.assertEqual("--import-realm" in args, index == 1)
            if restore.PYTHON in args:
                self.assertEqual(args[-1], realm)
            for data in fixture.inputs:
                self.assertNotIn(data.splitlines()[0].decode(), " ".join(args))

    def test_engine_is_stable_through_final_cleanup(self):
        for endpoint in ("unix:///var/run/docker.sock", "npipe:////./pipe/dockerDesktopLinuxEngine"):
            with self.subTest(endpoint=endpoint):
                fixture = Fixture()
                fixture.endpoint = endpoint
                self.assertEqual(self.execute(fixture), 0)
                self.assertNotEqual(fixture.endpoint, endpoint)
                self.assertEqual({host for host, _, _ in fixture.commands}, {endpoint})
                self.assertFalse(fixture.live)

    def test_remote_context_stops_before_creation(self):
        fixture = Fixture()
        fixture.endpoint = "ssh://example.invalid"
        self.assertEqual(self.execute(fixture), 1)
        self.assertFalse(fixture.commands)

    def test_probe_exit_matters_even_with_valid_output(self):
        fixture = Fixture()
        fixture.probe_status = b"exited:1"
        self.assertEqual(self.execute(fixture), 1)
        self.assertFalse(fixture.live)

    def test_archive_commands(self):
        fixture = Fixture()
        self.assertEqual(self.execute(fixture), 0)
        commands = [args for _, action, args in fixture.commands if action == "exec"]
        dump, = [args for args in commands if "pg_dump" in args]
        self.assertEqual(dump[dump.index("pg_dump"):], ["pg_dump", "-h", "/work", "-Fc", "keycloak"])
        load, = [args for args in commands if "pg_restore" in args]
        self.assertEqual(load[load.index("pg_restore"):],
                         ["pg_restore", "-h", "/work", "--exit-on-error", "--single-transaction",
                          "--no-owner", "--role=keycloak", "-d", "keycloak"])

    def test_rejects_mismatches_and_incomplete_recovery(self):
        for index, value in [(0, b"absent"), (0,b""), (1,b"a"*64), (2,b"absent"), (2,b"b"*64)]:
            with self.subTest(stage=index):
                fixture = Fixture()
                fixture.results[index] = value
                self.assertEqual(self.execute(fixture), 1)
                self.assertFalse(fixture.live)
        for field, value in [("dump",b""),("owner",b"f")]:
            fixture = Fixture()
            setattr(fixture, field, value)
            self.assertEqual(self.execute(fixture), 1)
            self.assertFalse(fixture.live)

    def test_cli_failures_clean_up_every_created_container(self):
        for command in ("create", "start", "pg_dump", "pg_restore", "inspect", "psql", restore.SETUP):
            fixture = Fixture()
            fixture.fail = command
            self.assertEqual(self.execute(fixture), 1)
            self.assertFalse(fixture.live)

    def test_unconfirmed_cleanup_is_a_failure(self):
        fixture = Fixture()
        fixture.fail_cleanup = True
        self.assertEqual(self.execute(fixture), 1)
        self.assertTrue(fixture.live)

    def test_no_external_file_or_server_arguments(self):
        fixture = Fixture()
        self.assertEqual(self.execute(fixture, ["backup.dump"]), 2)
        self.assertEqual(fixture.creates, [])

    def test_timeout_and_ambiguous_cleanup(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 30)):
            with self.assertRaises(restore.Failed):
                restore.invoke("ps")
        endpoint = "unix:///var/run/docker.sock"
        replies = [subprocess.CompletedProcess([], 0, data, b"") for data in
                   (endpoint.encode() + b"\n", b"a"*64 + b"\n" + b"b"*64 + b"\n")]
        with patch.object(subprocess, "run", side_effect=replies) as runner:
            with restore.local_engine(), self.assertRaisesRegex(restore.Failed, "confirm container cleanup"):
                restore.cleanup("sample")
        self.assertEqual([call.args[0] for call in runner.call_args_list], [
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            ["docker", "--host", endpoint, "ps", "-aq", "--no-trunc", "--filter", "label=sample"],
        ])

    def test_image_pins_follow_the_installed_module(self):
        base = Path(restore.__file__).resolve().parents[1] / "base"
        for file, pin in [("database.yaml", restore.DATABASE), ("keycloak.yaml", restore.IDENTITY)]:
            self.assertIn(pin, (base/file).read_text(encoding="utf-8"))


class WitnessTest(unittest.TestCase):
    issuer = "https://identity.example.invalid/realms/example"
    keys = [{"kid":name, "kty":"RSA", "use":"sig", "n":name, "e":"AQAB"} for name in ("one","two")]

    def witness(self, keys, **changes):
        config = dict(issuer=self.issuer, jwks_uri=self.issuer+"/protocol/openid-connect/certs")
        config.update(changes)
        with patch.object(probe, "fetch", side_effect=[(200,json.dumps(config)),
                                                      (200,json.dumps({"keys":keys}))]):
            return probe.witness("example")

    def test_key_order_independent_and_material_required(self):
        original = self.witness(self.keys)
        self.assertEqual(original, self.witness(list(reversed(self.keys))))
        self.assertNotEqual(original, self.witness([self.keys[0],dict(self.keys[1], n="changed")]))
        for keys in ([],[dict(self.keys[0],use="enc")],[dict(self.keys[0],n="")]):
            with self.assertRaises(ValueError):
                self.witness(keys)
        for field in ("issuer","jwks_uri"):
            with self.assertRaises(ValueError):
                self.witness(self.keys, **{field:"https://other.example.invalid"})

    def test_master_must_be_ready_before_blank_control(self):
        with patch.object(probe, "discovery", side_effect=[(200, b""), (404, b"")]) as read:
            self.assertEqual(probe.run("sample"), "absent")
            self.assertEqual([c.args for c in read.call_args_list], [("master",), ("sample",)])
        with patch.object(probe, "discovery", side_effect=[OSError(), (503, b"")]) as read, \
                patch.object(probe.time, "monotonic", side_effect=[0, 1, 2, 151]), \
                patch.object(probe.time, "sleep"), self.assertRaises(TimeoutError):
            probe.run("sample")
        self.assertEqual([c.args for c in read.call_args_list], [("master",), ("master",)])

    def test_unavailable_is_not_absent(self):
        with patch.object(probe, "fetch", return_value=(404,b"")):
            self.assertEqual(probe.witness("example"), "absent")
        with patch.object(probe, "fetch", return_value=(503,b"")), self.assertRaises(ValueError):
            probe.witness("example")
        with patch.object(probe.time, "monotonic", side_effect=[1,152]), self.assertRaises(TimeoutError):
            probe.run("example")
