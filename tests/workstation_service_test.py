"""Configuration, containment and state boundaries for the operator-run local service."""
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import time
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from modules.gateway.admin.workstation_service import config, processes, state, supervisor
from modules.gateway.admin.workstation_service.__main__ import logon
from platformctl.common import Invalid


def profile():
    return f"""gateway = 18210
admin = 18211
metrics = 18212
readiness = 18213
[[service]]
name = "stock"
backend = 18214
command = {json.dumps([sys.executable, "-IB", "example.py"])}
[[service]]
name = "guide"
backend = 18215
command = {json.dumps([sys.executable, "-IB", "other.py"])}
""".encode()


class ProfileTest(unittest.TestCase):
    def test_distinct_routes_tokens_and_digest_only(self):
        services = config.read_profile(profile())
        digest = hashlib.sha256(b"synthetic-client").hexdigest()
        manifest = config.configuration(services, digest)
        self.assertNotIn("synthetic-client", json.dumps(manifest))
        self.assertEqual(manifest["gateways"]["default"], {"port": 18210, "bindAddress": "127.0.0.1"})
        self.assertEqual(len(manifest["routes"]), 2)
        for route, name in zip(manifest["routes"], services):
            self.assertEqual(route["matches"], [{"path": {"exact": f"/{name}/mcp"}}])
            self.assertEqual(route["policies"]["apiKey"]["keys"], [{"keyHash": "sha256:" + digest}])
            self.assertEqual(route["policies"]["apiKey"]["mode"], "strict")
            mcp = route["backends"][0]["mcp"]
            self.assertEqual(mcp["sseKeepAlive"], "5s")
            self.assertTrue(mcp["dnsRebindingProtection"])
            target, = mcp["targets"]
            self.assertEqual(target["mcp"]["host"], f"http://127.0.0.1:{services[name][1]}/mcp")
            self.assertEqual(target["policies"]["backendAuth"]["key"], {"file": f"{name}.token"})

    def test_refuse_ambiguous_routes_or_commands(self):
        sample = profile()
        for bad in (b"", b"\xff", b"x" * 17000, sample + b"unknown=1\n", sample.replace(b"guide", b"stock"),
                    sample.replace(b"18214", b"18215"), sample.replace(b"18215", b"18212"),
                    sample.replace(b"18211", b"true"), sample.replace(b"guide", b"../docs"),
                    sample.replace(json.dumps(sys.executable).encode(), b'"relative"'),
                    sample.replace(b'"-IB"', b'1'), sample.replace(b'"-IB"', b'""'),
                    sample.replace(b"[[service]]", b"[[other]]")):
            with self.assertRaises(Invalid):
                config.read_profile(bad)

    @unittest.skipUnless(os.name == "nt", "Windows device names")
    def test_device_names_refused_before_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec, dest = Path(tmp) / "spec", Path(tmp) / "new"
            for name in (b"con", b"aux", b"nul", b"com1", b"lpt9", b"prn"):
                spec.write_bytes(profile().replace(b"stock", name))
                with self.assertRaisesRegex(Invalid, "reserved"):
                    state.install(dest, spec, Path(__file__))
                self.assertFalse(dest.exists())
            for name in (b"console", b"null", b"com10", b"lpt99"):
                self.assertIn(name.decode(), config.read_profile(profile().replace(b"stock", name)))


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.gateway, self.backends = supervisor.workers(Path("state"), config.read_profile(profile()))
        self.child = self.enterContext(patch.object(processes, "Child"))
        self.verify = self.enterContext(patch.object(state, "verify"))
        self.enterContext(patch.object(supervisor, "event"))
        self.child.return_value.pid = 180
        self.child.return_value.alive.return_value = True
        self.child.return_value.exited_cleanly.return_value = False
        self.ports = {p: [] for p in range(18210, 18216)}

    def test_no_external_listener_and_pin_checked_before_every_spawn(self):
        g = self.gateway
        self.ports[18210] = [190]
        self.assertFalse(g.advance(Path("."), self.ports, 0))
        self.child.assert_not_called()
        self.ports[18210] = []
        self.assertFalse(g.advance(Path("."), self.ports, 1))
        self.child.return_value.alive.return_value = False
        self.assertFalse(g.advance(Path("."), self.ports, 2))
        self.assertEqual(g.retry_at, 3)
        g.advance(Path("."), self.ports, 2.5)
        self.assertEqual(self.child.call_count, 1)
        self.verify.side_effect = Invalid("changed executable")
        g.advance(Path("."), self.ports, 3)
        self.assertEqual(self.verify.call_count, 2)
        self.assertEqual(self.child.call_count, 1)
        self.assertEqual(g.status, "binary verification failed")
        self.assertEqual(g.retry_at, 5)
        for _ in range(10):
            g.failure(Path("."), "failed", 6)
        self.assertEqual(g.retry_at, 6 + supervisor.MAX_DELAY)

    def test_lost_or_ambiguous_listener_stops_gateway(self):
        for bad in ([], [None], [171], [180, 191]):
            with self.subTest(bad=bad), patch.object(processes, "listeners", return_value=self.ports):
                for w in [self.gateway, *self.backends.values()]:
                    w.child = self.child.return_value
                    w.status = "listening"
                    for port in w.ports:
                        self.ports[port] = [180]
                self.ports[18214] = bad
                supervisor.tick(Path("."), self.gateway, self.backends)
                self.assertIsNone(self.gateway.child)
                self.assertIsNone(self.backends["stock"].child)
                self.assertIsNotNone(self.backends["guide"].child)

    def test_listener_table_failure_stops_gateway(self):
        self.gateway.child = self.child.return_value
        with patch.object(processes, "listeners", side_effect=OSError):
            supervisor.tick(Path("."), self.gateway, self.backends)
        self.assertIsNone(self.gateway.child)

    def test_gateway_crash_still_backs_off_during_clean_backend_exit(self):
        worker = self.backends["stock"]
        gateway = self.gateway
        gateway.failures = 1
        gateway.child = Mock(pid=181)
        gateway.child.alive.return_value = False
        gateway.child.program_alive.return_value = False
        worker.child = Mock(pid=180)
        worker.child.alive.return_value = False
        worker.child.exited_cleanly.return_value = True
        worker.listening_since = 1
        with patch.object(processes, "listeners", return_value=self.ports), patch.object(supervisor, "time") as clock:
            clock.monotonic.return_value = 15
            supervisor.tick(Path("."), gateway, {"stock": worker})
        self.assertEqual((worker.failures, worker.retry_at), (0, 0))
        self.assertEqual((gateway.failures, gateway.retry_at), (2, 17))

    def test_conflict_stops_gateway_before_backend_teardown(self):
        gateway = self.gateway
        gateway.child = Mock(pid=181)
        worker = self.backends["stock"]
        worker.child = Mock(pid=180)
        self.ports[18214] = [190]
        order = []
        gateway.child.close.side_effect = lambda: order.append("gateway")
        worker.child.close.side_effect = lambda: order.append("backend")
        with patch.object(processes, "listeners", return_value=self.ports):
            supervisor.tick(Path("."), gateway, {"stock": worker})
        self.assertEqual(order, ["gateway", "backend"])
        self.assertIsNone(gateway.child)

    def test_startup_timeout_and_reset_after_stability(self):
        worker = self.backends["stock"]
        worker.advance(Path("."), self.ports, 0)
        worker.advance(Path("."), self.ports, supervisor.START_TIMEOUT)
        self.assertEqual(worker.failures, 1)
        worker.advance(Path("."), self.ports, worker.retry_at)
        self.ports[18214] = [180]
        bound = worker.started + supervisor.START_TIMEOUT - 1
        self.assertTrue(worker.advance(Path("."), self.ports, bound))
        self.assertTrue(worker.advance(Path("."), self.ports, bound + 1))
        self.assertEqual(worker.failures, 1)
        self.assertTrue(worker.advance(Path("."), self.ports, bound + supervisor.START_TIMEOUT))
        self.assertEqual(worker.failures, 0)

    def test_delayed_listening_keeps_the_backoff_on_an_early_exit(self):
        worker = self.backends["stock"]
        worker.failure(Path("."), "exited", 0)
        worker.advance(Path("."), self.ports, 1)
        self.ports[18214] = [180]
        self.assertTrue(worker.advance(Path("."), self.ports, 30))
        self.assertTrue(worker.advance(Path("."), self.ports, 31))
        self.child.return_value.alive.return_value = False
        worker.advance(Path("."), self.ports, 32)
        self.assertEqual(worker.retry_at, 34)

    def test_repeated_healthy_clean_exits_restart_on_next_tick(self):
        worker = self.backends["stock"]
        child = self.child.return_value
        for start in (0, 10, 20):
            child.alive.return_value = True
            worker.advance(Path("."), self.ports, start)
            self.ports[18214] = [child.pid]
            self.assertTrue(worker.advance(Path("."), self.ports, start + 0.25))
            child.alive.return_value = False
            child.exited_cleanly.return_value = True
            self.ports[18214] = []
            self.assertFalse(worker.advance(Path("."), self.ports, start + 10))
            self.assertIsNone(worker.child)
            self.assertLessEqual(worker.retry_at, start + 10)
            self.assertEqual(worker.failures, 0)
        self.assertEqual(self.child.call_count, 3)

    def test_short_unready_failed_and_gateway_exits_still_back_off(self):
        for name, duration, bound, clean in (("stock", 9.99, True, True), ("stock", 12, False, True),
                                             ("stock", 12, True, False), (supervisor.GATEWAY, 12, True, True)):
            with self.subTest(name=name, duration=duration, bound=bound, clean=clean):
                worker = supervisor.Worker(name, [], [18214])
                child = self.child.return_value
                for start, delay in ((0, 1), (20, 2)):
                    child.alive.return_value = True
                    worker.advance(Path("."), self.ports, start)
                    if bound:
                        self.assertTrue(worker.advance(Path("."), {18214: [child.pid]}, start + 1))
                    child.alive.return_value = False
                    child.exited_cleanly.return_value = clean
                    worker.advance(Path("."), self.ports, start + duration)
                    self.assertEqual(worker.retry_at, start + duration + delay)

    def test_missing_healthy_listener_still_backs_off_after_one_tick(self):
        worker = self.backends["stock"]
        worker.advance(Path("."), self.ports, 0)
        self.assertTrue(worker.advance(Path("."), {18214: [180]}, 1))
        self.assertFalse(worker.advance(Path("."), self.ports, 11))
        self.assertFalse(worker.advance(Path("."), self.ports, 11.25))
        self.assertIsNone(worker.child)
        self.assertEqual(worker.retry_at, 12.25)

    def test_refusal_precedes_stop_status_or_restart(self):
        for command in ("stop", "restart", "status"):
            with patch.object(state, "checked", side_effect=Invalid("untrusted")), \
                    patch.object(supervisor, "running") as running:
                with self.assertRaisesRegex(Invalid, "untrusted"):
                    supervisor.control(Path("unsafe"), command, "stock")
                running.assert_not_called()


class ChildTest(unittest.TestCase):
    def test_listener_replacement_closes_live_gateway_before_backend_cleanup(self):
        script = ("import pathlib, socket, sys, time\n"
                  "s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen()\n"
                  "pathlib.Path(sys.argv[1]).write_text(str(s.getsockname()[1]))\n"
                  "while not pathlib.Path('release').exists(): time.sleep(0.01)\n"
                  "if sys.argv[1]=='stock': s.close(); pathlib.Path('released').touch()\n"
                  "time.sleep(30)")
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as replacement:
            root = Path(tmp)
            gateway = supervisor.Worker(supervisor.GATEWAY, [], [])
            stock = supervisor.Worker("stock", [], [])
            try:
                for worker in (gateway, stock):
                    argv = [sys.executable, "-IB", "-c", script, worker.name]
                    worker.child = processes.Child(argv, supervisor.environment(), root)
                    marker = root / worker.name
                    deadline = time.monotonic() + 6
                    while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    worker.ports = [int(marker.read_text())]
                    owners = processes.listeners(worker.ports, [worker.child.pid])
                    self.assertTrue(worker.advance(root, owners, time.monotonic()))
                (root / "release").touch()
                while not (root / "released").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                replacement.bind(("127.0.0.1", stock.ports[0]))
                replacement.listen()
                gateway.failures, gateway.retry_at = 2, 3
                close = stock.child.close
                observed = []

                def check_before_cleanup():
                    observed.append(gateway.child is None)
                    with socket.socket() as client:
                        client.settimeout(1)
                        observed.append(client.connect_ex(("127.0.0.1", gateway.ports[0])) != 0)
                    close()

                with patch.object(stock.child, "close", check_before_cleanup):
                    supervisor.tick(root, gateway, {"stock": stock})
                self.assertEqual(observed, [True, True])
                self.assertEqual((gateway.failures, gateway.retry_at), (2, 3))
                self.assertEqual(stock.status, "unexpected listener")
            finally:
                gateway.stop("done")
                stock.stop("done")

    def test_late_observation_does_not_make_a_short_clean_run_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = ("import pathlib, socket, time\n"
                      "s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen()\n"
                      "pathlib.Path('port').write_text(str(s.getsockname()[1]))\n"
                      "while not pathlib.Path('end').exists(): time.sleep(0.01)")
            worker = supervisor.Worker("stock", [sys.executable, "-IB", "-c", script], [18214])
            try:
                worker.advance(root, {18214: []}, 0)
                marker = root / "port"
                deadline = time.monotonic() + 6
                while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
                    time.sleep(0.02)
                worker.ports = [int(marker.read_text())]
                owners = processes.listeners(worker.ports, [worker.child.pid])
                self.assertTrue(worker.advance(root, owners, 0.25))
                (root / "end").touch()
                while worker.child.alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(worker.child.alive())
                worker.advance(root, {worker.ports[0]: []}, 10.15)
                self.assertEqual((worker.failures, worker.retry_at), (1, 11.15))
            finally:
                worker.stop("done")

    def test_listener_closes_before_exit_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = ("import pathlib, socket, time\n"
                      "s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen()\n"
                      "pathlib.Path('port').write_text(str(s.getsockname()[1]))\n"
                      "while not pathlib.Path('end').exists(): time.sleep(0.01)\n"
                      "s.close()\n"
                      "while not pathlib.Path('exit').exists(): time.sleep(0.01)")
            worker = supervisor.Worker("stock", [sys.executable, "-IB", "-c", script], [18214])
            gateway = supervisor.Worker(supervisor.GATEWAY, [], [])
            gateway.status = "listening"
            try:
                worker.advance(root, {18214: []}, time.monotonic())
                deadline = time.monotonic() + 6
                marker = root / "port"
                while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
                    time.sleep(0.02)
                port = int(marker.read_text())
                worker.ports = [port]

                def owners():
                    return processes.listeners([port], [worker.child.pid])

                self.assertTrue(worker.advance(root, owners(), time.monotonic()))
                # The child must really cross the healthy runtime threshold.
                time.sleep(supervisor.MIN_CLEAN_RUNTIME + 0.25)
                deadline = time.monotonic() + 6
                (root / "end").touch()
                while owners()[port] and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(owners()[port])
                supervisor.tick(root, gateway, {"stock": worker})
                self.assertEqual(gateway.status, "waiting for backends")
                self.assertEqual(worker.failures, 0)
                (root / "exit").touch()
                while worker.child.alive() and time.monotonic() < deadline:
                    time.sleep(0.02)
                supervisor.tick(root, gateway, {"stock": worker})
                self.assertEqual(worker.status, "clean exit")
                self.assertEqual(worker.failures, 0)
            finally:
                worker.stop("done")

    def test_repeated_fast_zero_exits_back_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = supervisor.Worker("stock", [sys.executable, "-IB", "-c", "pass"], [18214])
            try:
                for start, delay in ((0, 1), (2, 2)):
                    worker.advance(root, {18214: []}, start)
                    deadline = time.monotonic() + 5
                    while worker.child.alive() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    worker.advance(root, {18214: []}, start + 0.5)
                    self.assertEqual(worker.retry_at, start + 0.5 + delay)
            finally:
                worker.stop("done")

    def test_child_reports_real_exit_status(self):
        for code in (0, 17):
            with self.subTest(code=code):
                child = processes.Child([sys.executable, "-IB", "-c", f"raise SystemExit({code})"],
                                        supervisor.environment(), Path.cwd())
                try:
                    end = time.monotonic() + 5
                    while child.alive() and time.monotonic() < end:
                        time.sleep(0.01)
                    self.assertFalse(child.alive())
                    self.assertEqual(child.exited_cleanly(), code == 0)
                finally:
                    child.close()


class ProtectionTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows security descriptors")
    def test_windows_owners_inheritance_and_effective_rights(self):
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File",
                                 Path(__file__).with_name("workstation_acl.ps1")], timeout=30, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), b"ACL cases passed")

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_live_status_reader_releases_and_persistent_denial_surfaces(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            state.put(path, b"old")
            with path.open("rb") as stream:
                release = threading.Timer(0.08, stream.close)
                release.start()
                try:
                    state.put(path, b"new")
                finally:
                    release.join()
            with path.open("rb") as stream:
                self.assertEqual(stream.read(), b"new")
                with self.assertRaises(PermissionError):
                    state.put(path, b"denied")
            self.assertEqual(path.read_bytes(), b"new")
            self.assertEqual(list(path.parent.iterdir()), [path])

    @unittest.skipUnless(os.name == "nt", "Windows protected state")
    def test_windows_stop_rejects_an_unsafe_tree_with_a_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve()
            (path / ".git").mkdir()
            result = subprocess.run([sys.executable, "-B", "-m", "modules.gateway.admin.workstation_service",
                                     "stop", path], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1)
            shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            guard = Path(state.__file__).with_name("check-state.ps1")
            refusal = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File", guard, "-Folder", path],
                                     capture_output=True, encoding="utf-8", timeout=30)
            self.assertEqual(refusal.returncode, 1)
            location, account, reason = refusal.stdout.strip().split(" - ", 2)
            self.assertIn(Path(location), (path, *path.parents))
            self.assertTrue(account)
            if reason == "do not use a checkout for state":
                self.assertEqual(Path(location), path)
            else:
                self.assertRegex(reason, "owner|Delete|Modify|ChangePermissions|TakeOwnership|FullControl|Write|Read")
            self.assertEqual(result.stderr.strip(), "workstation: " + refusal.stdout.strip())
            self.assertEqual(result.stdout, "")

    def test_posix_owners_access_links_and_ancestors(self):
        path = Path("state")
        with patch.object(os, "geteuid", create=True, return_value=123):
            for mode, uid, above, reason in (
                    (stat.S_IFDIR | 0o700, 456, False, "owner"),
                    (stat.S_IFDIR | 0o755, 456, True, "owner"),
                    (stat.S_IFDIR | 0o775, 123, True, "write/delete"),
                    (stat.S_IFDIR | 0o707, 0, True, "write/delete"),
                    (stat.S_IFDIR | 0o750, 123, False, "group"),
                    (stat.S_IFREG | 0o604, 123, False, "group"),
                    (stat.S_IFLNK, 123, False, "symbolic link"),
                    (stat.S_IFREG, 123, True, "expected parent")):
                info = SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=44)
                with self.assertRaisesRegex(Invalid, f"state.*{reason}"):
                    state.check_posix(path, info, above)
            info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o1777, st_uid=0, st_gid=0)
            state.check_posix(path, info, True)

    def test_inspection_denial_reports_account_path_and_operation(self):
        def denied():
            raise PermissionError()
        with self.assertRaisesRegex(Invalid, "^sample - .+ - cannot inspect permissions$"):
            state.accessible(Path("sample"), denied)

    def test_invalid_paths_and_unverified_binary(self):
        for path in (Path("relative"), Path.cwd().anchor, Path.cwd() / ".." / "state"):
            with self.assertRaisesRegex(Invalid, "absolute"):
                state.checked(Path(path))
        with self.assertRaisesRegex(Invalid, "pinned"):
            state.verify(Path(__file__))

    def test_sharing_failures_are_bounded_and_other_errors_surface(self):
        with patch("time.sleep") as delay:
            error = PermissionError("sharing violation")
            error.winerror = 32
            replies = iter([error, error, "ready"])

            def attempt():
                result = next(replies, error)
                if isinstance(result, Exception):
                    raise result
                return result

            self.assertEqual(state.retry_sharing(attempt), "ready")
            self.assertEqual(delay.call_count, 2)
            with self.assertRaises(PermissionError):
                state.retry_sharing(attempt)
            self.assertEqual(delay.call_count, 12)
            error.winerror = 87
            with self.assertRaises(PermissionError):
                state.retry_sharing(attempt)
            self.assertEqual(delay.call_count, 12)

    def test_startup_waits_for_status_probe_but_refuses_a_live_supervisor(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe = state.locked(root)
            probe.__enter__()
            release = threading.Timer(0.06, probe.__exit__, args=(None, None, None))
            release.start()
            try:
                with state.locked(root, startup=True):
                    with self.assertRaisesRegex(Invalid, "running or state is in use"):
                        with state.locked(root, startup=True):
                            self.fail("overlapping supervisors")
            finally:
                release.join()

    def test_serve_preserves_unrelated_status_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(state, "checked"):
            root = Path(tmp)
            status = root / "status.json"
            status.write_bytes(b"unrelated")
            with self.assertRaisesRegex(Invalid, "no installation"):
                supervisor.serve(root)
            self.assertEqual(status.read_bytes(), b"unrelated")

    def test_startup_hides_stale_generation_before_removal(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(state, "checked"):
            root = Path(tmp)
            (root / "profile.toml").write_bytes(profile())
            state.put(root / "status.json", b'{"pid":1,"generation":"previous"}')
            original = Path.unlink

            def before_unlink(path, **kwargs):
                if path.name == "status.json":
                    for command in ("status", "stop"):
                        with self.assertRaisesRegex(Invalid, "starting or stopping"):
                            supervisor.control(root, command)
                    self.assertFalse((root / "control.json").exists())
                    raise Invalid("interrupted before unlink")
                return original(path, **kwargs)

            with patch.object(state, "prepare", return_value=config.read_profile(profile())), \
                    patch.object(Path, "unlink", before_unlink), self.assertRaisesRegex(Invalid, "interrupted"):
                supervisor.serve(root)

    def test_failed_startup_releases_service_before_readers_resume(self):
        from contextlib import contextmanager
        with tempfile.TemporaryDirectory() as tmp, patch.object(state, "checked"):
            root = Path(tmp)
            (root / "profile.toml").write_bytes(profile())
            state.put(root / "status.json", b'{"pid":1,"generation":"previous","gateway":{},"services":{}}')
            original = state.locked
            observed = []

            @contextmanager
            def pause_after_unlock(folder, **kwargs):
                try:
                    with original(folder, **kwargs):
                        yield
                finally:
                    if kwargs.get("publication"):
                        with patch.object(state, "locked", original):
                            for command in ("status", "stop"):
                                observed.append(supervisor.control(folder, command))
                                self.assertEqual(observed[-1], {"status": "stopped"})

            with patch.object(state, "locked", pause_after_unlock), \
                    patch.object(state, "prepare", side_effect=Invalid("startup failed")), \
                    self.assertRaisesRegex(Invalid, "startup failed"):
                supervisor.serve(root)
            self.assertEqual(observed, [{"status": "stopped"}] * 2)
            self.assertFalse((root / "control.json").exists())

    def test_startup_hides_stale_generation_before_preparation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(state, "checked"):
            root = Path(tmp)
            state.put(root / "status.json", b'{"pid":1,"generation":"previous"}')

            def probe(folder):
                for command in ("status", "stop"):
                    with self.assertRaisesRegex(Invalid, "starting or stopping"):
                        supervisor.control(folder, command)
                self.assertFalse((folder / "control.json").exists())
                raise Invalid("end startup trial")

            (root / "profile.toml").touch()
            with patch.object(state, "prepare", probe), self.assertRaisesRegex(Invalid, "end startup trial"):
                supervisor.serve(root)

    def test_control_ignores_stale_pid_and_does_not_signal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state.put(root / "status.json", b'{"pid":1}')
            self.assertIsNone(supervisor.running(root))
            with state.locked(root):
                with self.assertRaises(Invalid):
                    with state.locked(root):
                        self.fail("overlapping service lock")

    def test_restart_requires_acknowledgement_of_this_request(self):
        def report(pid):
            return dict(generation="test", restarted=None, services={"stock": dict(pid=pid, status="listening")})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reports = iter([report(1), report(2), None])

            def running(folder):
                (folder / "control.json").unlink(missing_ok=True)
                return next(reports)

            with patch.object(supervisor, "running", running), patch.object(supervisor, "time"), \
                    self.assertRaisesRegex(Invalid, "supervisor changed"):
                supervisor.time.monotonic.return_value = 1
                supervisor.send_control(root, "restart", "stock")

    def test_restart_refuses_old_supervisor_before_submitting_request(self):
        old = dict(generation="test", services={"stock": dict(pid=1, status="listening")})
        with tempfile.TemporaryDirectory() as tmp, patch.object(supervisor, "running", side_effect=[old, None]):
            root = Path(tmp)
            with self.assertRaisesRegex(Invalid, "restart acknowledgement"):
                supervisor.send_control(root, "restart", "stock")
            self.assertFalse((root / "control.json").exists())


@unittest.skipUnless(sys.platform == "linux", "the POSIX on-disk contract")
class LinuxStorageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "private"
        self.path.mkdir(mode=0o700)

    def test_trial_refuses_unsafe_parent_and_replaced_directory(self):
        import importlib.util
        script = Path(__file__).resolve().parents[1] / "modules/gateway/tests/workstation_service.py"
        spec = importlib.util.spec_from_file_location("trial", script)
        trial = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(trial)
        self.path.chmod(0o755)
        with self.assertRaisesRegex(Invalid, "group"):
            with trial.trial_directory(self.path):
                self.fail("unsafe trial parent")
        self.path.chmod(0o700)
        with self.assertRaisesRegex(Invalid, "changed"):
            with trial.trial_directory(self.path) as base:
                base.rename(self.path / "original")
                base.mkdir(mode=0o700)
                marker = base / "unrelated"
                marker.write_bytes(b"keep")
        self.assertEqual(marker.read_bytes(), b"keep")

    def test_dead_gateway_with_paused_group_leader_still_backs_off(self):
        import signal
        gateway = supervisor.Worker(supervisor.GATEWAY, [], [18210])
        stock = supervisor.Worker("stock", [], [18214])
        script = ("import pathlib, time, sys\n"
                  "while not pathlib.Path('end').exists(): time.sleep(0.01)\n"
                  "sys.exit(int(sys.argv[1]))")
        try:
            for worker, code in ((stock, "0"), (gateway, "17")):
                worker.started = time.monotonic()
                worker.child = processes.Child([sys.executable, "-IB", "-c", script, code],
                                               supervisor.environment(), self.root)
                worker.listening_since = worker.started
            time.sleep(supervisor.MIN_CLEAN_RUNTIME + 0.25)
            leader = gateway.child.handle.pid
            os.kill(leader, signal.SIGSTOP)
            end = time.monotonic() + 5
            while os.waitid(os.P_PID, leader, os.WSTOPPED | os.WNOHANG) is None:
                self.assertLess(time.monotonic(), end)
                time.sleep(0.01)
            (self.root / "end").touch()
            status = Path("/proc") / str(gateway.child.pid) / "status"
            while stock.child.alive() or "State:\tZ" not in status.read_text():
                self.assertLess(time.monotonic(), end)
                time.sleep(0.01)
            self.assertTrue(gateway.child.alive())
            now = time.monotonic()
            supervisor.tick(self.root, gateway, {"stock": stock})
            self.assertEqual(gateway.failures, 1)
            self.assertGreaterEqual(gateway.retry_at, now + 1)
            if stock.child:
                # Some kernels deny access to the zombie's /proc/PID/fd.
                # That tick can only stop the gateway and reap its leader.
                self.assertEqual(gateway.status, "exited")
                supervisor.tick(self.root, gateway, {"stock": stock})
            self.assertEqual((stock.status, stock.failures), ("clean exit", 0))
        finally:
            gateway.stop("done")
            stock.stop("done")

    def test_protected_flat_files_and_checkout_refusal(self):
        sample = self.path / "one"
        state.put(sample, b"fixture")
        self.assertEqual(sample.stat().st_mode & 0o777, 0o600)
        state.checked(self.path)
        sample.chmod(0o644)
        with self.assertRaisesRegex(Invalid, "group"):
            state.checked(self.path)
        sample.chmod(0o600)
        linked = self.path / "another"
        linked.hardlink_to(sample)
        with self.assertRaisesRegex(Invalid, r" - uid [0-9]+ - .*without links"):
            state.checked(self.path)
        linked.unlink()
        linked.symlink_to(sample)
        with self.assertRaisesRegex(Invalid, "symbolic link"):
            state.checked(self.path)
        linked.unlink()
        (self.root / ".git").mkdir()
        with self.assertRaisesRegex(Invalid, "checkout"):
            state.checked(self.path)

    def test_migration_preserves_credentials_and_never_merges_with_existing_state(self):
        spec = self.root / "profile"
        spec.write_bytes(profile())
        binary = self.root / "fixture"
        binary.write_bytes(b"synthetic fixture")
        pin = hashlib.sha256(binary.read_bytes()).hexdigest()
        dest = self.root / "moved here"
        with patch.dict(config.PINS, {"linux": pin}):
            with self.assertRaisesRegex(Invalid, "no installation"):
                state.migrate(self.path, dest)
            self.assertFalse(dest.exists())
            self.assertEqual(list(self.path.iterdir()), [])
            state.install(self.path, spec, binary)
            with self.assertRaisesRegex(Invalid, "empty"):
                state.install(self.path, spec, binary)
            self.assertIn("ExecStart=", logon(self.path))
            with state.locked(self.path, control=True):
                before = {p.name: p.read_bytes() for p in self.path.iterdir()}
                with self.assertRaisesRegex(Invalid, "control request"):
                    state.migrate(self.path, dest)
                self.assertFalse(dest.exists())
                self.assertEqual({p.name: p.read_bytes() for p in self.path.iterdir()}, before)
            original = {p.name: p.read_bytes() for p in self.path.iterdir() if p.suffix in (".key", ".token")}
            self.assertEqual(len(set(original.values())), 3)
            with self.assertRaisesRegex(Invalid, "separate"):
                state.migrate(self.path, self.path / "nested")
            unexpected = self.path / "unexpected"
            state.put(unexpected, b"keep")
            with self.assertRaisesRegex(Invalid, "unexpected files"):
                state.migrate(self.path, dest)
            self.assertEqual(unexpected.read_bytes(), b"keep")
            unexpected.unlink()
            dest.mkdir(mode=0o700)
            state.put(dest / "unrelated", b"keep")
            with self.assertRaisesRegex(Invalid, "empty"):
                state.migrate(self.path, dest)
            self.assertEqual(list(dest.iterdir()), [dest / "unrelated"])
            (dest / "unrelated").unlink()
            state.migrate(self.path, dest)
            self.assertFalse(self.path.exists())
            for name, value in original.items():
                self.assertTrue((dest / name).read_bytes() == value)
            (dest / config.BINARY).write_bytes(b"changed")
            with self.assertRaisesRegex(Invalid, "pinned"):
                logon(dest)

    def test_migration_refuses_double_slash_alias_before_writing(self):
        spec = self.root / "profile"
        spec.write_bytes(profile())
        binary = self.root / "fixture"
        binary.write_bytes(b"synthetic fixture")
        dest = Path("/" + str(self.path)) / "moved"
        with patch.dict(config.PINS, {"linux": hashlib.sha256(binary.read_bytes()).hexdigest()}):
            state.install(self.path, spec, binary)
            before = {p.name: p.read_bytes() for p in self.path.iterdir()}
            with self.assertRaisesRegex(Invalid, "separate"):
                state.migrate(self.path, dest)
            self.assertFalse(dest.exists())
            self.assertEqual(before, {p.name: p.read_bytes() for p in self.path.iterdir()})

    def test_bad_credentials_block_startup_and_migration(self):
        spec = self.root / "profile"
        spec.write_bytes(profile())
        binary = self.root / "fixture"
        binary.write_bytes(b"synthetic fixture")
        dest = self.root / "moved"
        with patch.dict(config.PINS, {"linux": hashlib.sha256(binary.read_bytes()).hexdigest()}):
            state.install(self.path, spec, binary)
            for name in ("client.key", "stock.token", "guide.token"):
                path = self.path / name
                original = state.credential(path)
                for bad in (None, b"0" * 63, b"0" * 65, b"?" * 64):
                    with self.subTest(name=name, length=len(bad) if bad else None):
                        if bad is None:
                            path.unlink()
                        else:
                            state.put(path, bad)
                        with patch.object(supervisor, "workers", side_effect=AssertionError("accepted credential")), \
                                self.assertRaisesRegex(Invalid, name):
                            supervisor.serve(self.path)
                        with self.assertRaisesRegex(Invalid, name):
                            state.migrate(self.path, dest)
                        self.assertFalse(dest.exists())
                        self.assertFalse((self.path / "status.json").exists())
                state.put(path, original)

    def test_interrupted_cleanup_identifies_verified_destination(self):
        spec = self.root / "profile"
        spec.write_bytes(profile())
        binary = self.root / "fixture"
        binary.write_bytes(b"synthetic fixture")
        dest = self.root / "moved"
        original_unlink = Path.unlink

        def deny_one(path, *args, **kwargs):
            if path == self.path / "client.key":
                raise PermissionError()
            return original_unlink(path, *args, **kwargs)

        with patch.dict(config.PINS, {"linux": hashlib.sha256(binary.read_bytes()).hexdigest()}):
            state.install(self.path, spec, binary)
            original = state.credential(self.path / "client.key")
            with patch.object(Path, "unlink", deny_one), self.assertRaises(Invalid) as failure:
                state.migrate(self.path, dest)
            self.assertIn(str(dest), str(failure.exception))
            self.assertIn(str(self.path), str(failure.exception))
            self.assertIn("cleanup", str(failure.exception))
            state.verify(dest / config.BINARY)
            self.assertTrue(state.credential(dest / "client.key") == original)
            self.assertEqual(len(state.prepare(dest)), 2)

    def test_final_directory_removal_failure_names_usable_destination(self):
        spec = self.root / "profile"
        spec.write_bytes(profile())
        binary = self.root / "fixture"
        binary.write_bytes(b"synthetic fixture")
        dest = self.root / "moved"
        with patch.dict(config.PINS, {"linux": hashlib.sha256(binary.read_bytes()).hexdigest()}):
            state.install(self.path, spec, binary)
            with patch.object(Path, "rmdir", side_effect=PermissionError()), self.assertRaises(Invalid) as failure:
                state.migrate(self.path, dest)
            self.assertIn(str(dest), str(failure.exception))
            self.assertIn("cleanup", str(failure.exception))
            self.assertEqual(len(state.prepare(dest)), 2)

    def test_checkout_and_credential_refusals_name_account_and_path(self):
        (self.root / ".git").mkdir()
        with self.assertRaisesRegex(Invalid, f"^{self.root} - uid {os.geteuid()} - .*checkout"):
            state.checked(self.path)
        (self.root / ".git").rmdir()
        path = self.path / "client.key"
        state.put(path, b"0" * 64)
        path.chmod(0)
        options = {}
        uid = os.geteuid()
        if not uid:
            import pwd
            self.root.chmod(0o711)
            self.path.chmod(0o711)
            user = pwd.getpwnam("nobody")
            uid = user.pw_uid
            options = {"user": uid, "group": user.pw_gid, "extra_groups": []}
        result = subprocess.run([sys.executable, "-B", "-c",
                                 "from pathlib import Path; import sys; "
                                 "from modules.gateway.admin.workstation_service import state; "
                                 "state.credential(Path(sys.argv[1]))", path],
                                capture_output=True, text=True, timeout=10, **options)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{path} - uid {uid} - cannot read credential", result.stderr)

    def test_group_leader_interruption_releases_owned_listener(self):
        marker = self.root / "port"
        child = processes.Child([sys.executable, "-IB", "-c",
                                 "import socket,time,pathlib; s=socket.socket(); s.bind(('127.0.0.1',0)); "
                                 "s.listen(); pathlib.Path('port').write_text(str(s.getsockname()[1])); time.sleep(12)"],
                                supervisor.environment(), self.root)
        try:
            end = time.monotonic() + 5
            while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < end:
                time.sleep(0.05)
            port = int(marker.read_text())
            self.assertEqual(processes.listeners([port], [child.pid])[port], [child.pid])
            child.handle.kill()
            while child.alive() and time.monotonic() < end:
                time.sleep(0.05)
            self.assertFalse(child.alive())
        finally:
            child.close()
        # SIGKILL delivery is asynchronous. Require the listener to disappear
        # before the first retry, well before this fixture's own 12 s lifetime.
        end = time.monotonic() + 1
        while processes.listeners([port], [])[port] and time.monotonic() < end:
            time.sleep(0.01)
        with socket.socket() as replacement:
            replacement.bind(("127.0.0.1", port))
            replacement.listen()

    def test_stop_reports_unsafe_folder_and_ancestor_before_status(self):
        for target in (self.path, self.root):
            mode = target.stat().st_mode
            target.chmod(0o777)
            try:
                result = subprocess.run([sys.executable, "-B", "-m", "modules.gateway.admin.workstation_service",
                                         "stop", self.path], capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1)
                self.assertIn(str(target), result.stderr)
                self.assertIn("group", result.stderr)
                self.assertIn("access mode" if target == self.path else "write/delete", result.stderr)
            finally:
                target.chmod(mode)

    def test_unreadable_parent_and_state_report_the_failing_directory(self):
        if os.geteuid() == 0:
            # Root ignores read bits. Exercise the same CLI as an unprivileged user.
            import pwd
            self.root.chmod(0o711)
            account = pwd.getpwnam("nobody")
            options = {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": []}
        else:
            options = {}
        for target in (self.path, self.root):
            target.chmod(0)
            try:
                result = subprocess.run([sys.executable, "-B", "-m", "modules.gateway.admin.workstation_service",
                                         "stop", self.path], capture_output=True, text=True, timeout=15, **options)
                self.assertEqual(result.returncode, 1)
                self.assertIn(str(target), result.stderr)
                self.assertIn("uid ", result.stderr)
                self.assertIn("cannot inspect permissions", result.stderr)
            finally:
                target.chmod(0o700)

    def test_busy_controller_refuses_competing_stop_and_restart(self):
        (self.path / "profile.toml").write_bytes(profile())
        (self.path / "profile.toml").chmod(0o600)
        with state.locked(self.path, control=True):
            for args in (["stop"], ["restart", "stock"]):
                result = subprocess.run([sys.executable, "-B", "-m", "modules.gateway.admin.workstation_service",
                                         args[0], self.path, *args[1:]], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 1)
                self.assertIn("control request", result.stderr)
            self.assertFalse((self.path / "control.json").exists())
