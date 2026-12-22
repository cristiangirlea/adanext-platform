"""Synthetic launcher, owner and memory cases. No inspection of real processes."""
import ctypes
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from diagnose_test import invoke, proc
from platformctl import diagnose, mcp_copies, mcp_resident, mcp_snapshot as snap

MIB = diagnose.MIB


def plugin(pid, owner, location="one", extra=()):
    args = ["python", "-B", f"C:\\synthetic-private\\{location}\\plugin_server.py", *extra]
    return proc(pid, owner, **snap.classify("python.exe", args))


def compare(rows, sizes=None, labels=None):
    sizes = sizes if sizes is not None else {p.pid: MIB for p in rows}
    if labels is None:
        labels = {g["instance"]: "plugin" for g in diagnose.report(rows)["groups"]}
    return diagnose.report(rows, labels, resident=lambda p: sizes.get(p.pid))["comparison"]


class RepeatedLaunchTest(unittest.TestCase):
    def setUp(self):
        self.rows = [proc(1, client="claude"), plugin(2, 1),
                     proc(3, client="claude"), plugin(4, 3)]

    def test_keep_largest_resident_and_its_corresponding_commit(self):
        rows = self.rows + [proc(5, 2), proc(6, 4)]
        rows[1] = replace(rows[1], private=30*MIB, working=5*MIB)
        rows[3] = replace(rows[3], private=10*MIB, working=9*MIB)
        sizes = {2: 3*MIB, 4: 6*MIB, 5: MIB, 6: MIB}
        result = compare(rows, sizes)
        self.assertEqual(result, compare(rows[::-1], sizes))
        row, = result["rows"]
        self.assertEqual((row["instances"], row["processes"], len(row["owners"])), (2, 4, 2))
        self.assertEqual((row["resident_mib"], row["private_mib"]), (11, 44))
        self.assertEqual((result["extra_resident_mib"], result["extra_commit_mib"]), (4, 32))
        self.assertEqual(row["evidence"], "script-candidate")
        text = mcp_copies.summary(result)
        self.assertIn("extra private RAM 4.0 MiB, extra commit 32.0 MiB", text)
        self.assertIn("script candidate", text)
        self.assertNotIn("synthetic-private", text + json.dumps(result))

    def test_scope_and_visibility_boundaries(self):
        for other in (plugin(4, 3, "other"), plugin(4, 3, extra=["sensitive-value"]),
                      replace(plugin(4, 3), version="2.1.0"), replace(plugin(4, 3), http=True),
                      replace(plugin(4, 3), partial=True), replace(plugin(4, 3), launch=b""),
                      replace(plugin(4, 3), parent=999)):
            result = compare(self.rows[:-1]+[other])
            self.assertEqual(result["repeated_sets"], 0)
            self.assertIsNone(result["extra_resident_mib"])
            self.assertNotIn("sensitive-value", json.dumps(result))
        self.assertEqual(compare(self.rows, labels={diagnose.reference(self.rows[1]):"user"})["repeated_sets"], 0)
        self.rows[2] = proc(3, client="codex")
        self.assertEqual(compare(self.rows)["repeated_sets"], 0)

    def test_missing_private_working_set_blocks_estimate_instead_of_using_full_working_set(self):
        result = compare(self.rows, {2: 0})
        self.assertEqual((result["repeated_sets"], result["estimated_sets"]), (1, 0))
        self.assertIsNone(result["extra_resident_mib"])
        self.assertIsNone(result["extra_commit_mib"])
        self.assertTrue(result["rows"][0]["incomplete"])
        self.assertNotIn("extra private RAM", mcp_copies.summary(result))
        self.assertEqual(compare(self.rows, {2: 0, 4: MIB})["extra_resident_mib"], 0)

    def test_windows_launcher_and_native_and_python_shims_count_once(self):
        rows = [proc(1, client="claude")]
        for pid in (2, 10):
            for i, argv in enumerate((
                ["uv", "--directory", "C:\\synthetic", "run", "--frozen", "windows-mcp"],
                ["windows-mcp"], ["python", "C:\\synthetic\\windows-mcp.exe"],
                ["python", "C:\\synthetic\\windows-mcp.exe"],
            )):
                rows.append(proc(pid+i, pid+i-1 if i else 1, **snap.classify(argv[0]+".exe", argv)))
            rows.append(proc(pid+4, pid))
        row, = compare(rows)["rows"]
        self.assertEqual((row["server"], row["instances"], row["processes"]), ("windows-mcp", 2, 10))
        self.assertEqual(len(row["owners"]), 1)
        self.assertEqual(row["owners"][0]["instances"], 2)
        self.assertEqual(row["owners"][0]["resident_mib"], 10)
        self.assertEqual(row["owners"][0]["private_mib"], 20)
        self.assertEqual(row["extra_resident_mib"], 5)
        self.assertEqual(row["extra_commit_mib"], 10)

    def test_recognize_npm_targets_and_skip_desktop_subprocess_as_owner(self):
        for package, label in (("@modelcontextprotocol/server-pdf","pdf"),
                               ("@wonderwhy-er/desktop-commander@latest","desktop-commander")):
            launch = snap.classify("node.exe", ["node","npx-cli.js","-y",package])
            self.assertEqual(launch["package"], label)
        helper = snap.classify("desktop-helper", [])
        rows = [proc(1, client="claude"), proc(2, 1, **helper), plugin(3, 2)]
        result = diagnose.report(rows)
        self.assertEqual(len(result["sessions"]), 1)
        self.assertEqual(result["groups"][0]["session"], diagnose.reference(rows[0]))
        self.assertIn("--type=", snap.QUERY)
        self.assertRegex("python -B C:\\private\\plugin_server.py", snap.MARKERS)

    def test_unknown_registrations_show_repetition_but_no_savings(self):
        result = compare(self.rows, labels={})
        self.assertEqual(len(result["rows"]), 2)
        self.assertEqual(result["observed_repeats"][0]["instances"], 2)
        self.assertIsNone(result["extra_resident_mib"])
        self.assertEqual(result["estimated_sets"], 0)

    def test_unknown_runtime_wrappers_are_excluded(self):
        rows = []
        for pid, arg in ((1,"first"), (10,"second")):
            rows.extend([proc(pid, client="codex"),
                         proc(pid+1, pid, **snap.classify("uvx.exe", ["uvx","--from",arg,"mcp-server-git"])),
                         proc(pid+2, pid+1, **snap.classify("mcp-server-git.exe", ["mcp-server-git"]))])
        result = compare(rows)
        self.assertEqual(result["estimated_sets"], 0)
        self.assertTrue(all(r["incomplete"] for r in result["rows"]))
        rows[1] = proc(2, 1, **snap.classify("uvx.exe", []))
        self.assertIsNone(compare(rows)["extra_resident_mib"])

    def test_unresolved_launchers_outside_the_measured_family(self):
        rows = []
        for pid, arg in ((1,"first"), (10,"second")):
            rows.extend([proc(pid, client="codex"),
                         proc(pid+1, pid, **snap.classify("uvx.exe", ["uvx","--from",arg,"mcp-server-git"])),
                         proc(pid+2, pid+1, **snap.classify("mcp-server-git.exe", ["mcp-server-git"])),
                         proc(pid+3, pid+1)])
        self.assertEqual(compare(rows)["estimated_sets"], 0)
        rows[1] = proc(2, 1, **snap.classify("uvx.exe", []))
        rows[5] = proc(11, 10, wrapper=True)
        self.assertEqual(compare(rows)["estimated_sets"], 0)
        rows[1] = proc(2, 1, wrapper=True)
        self.assertEqual(compare(rows)["estimated_sets"], 1)

    def test_stale_helper_role_does_not_hide_exited_server(self):
        raw = json.dumps([2, 1, 20, "mcp-server-git.exe", 100, 100, False, None, 20, 30, True]).encode()
        with patch.object(snap.os,"name","nt"), patch.dict(snap.os.environ, SystemRoot="synthetic"), \
                patch.object(snap.subprocess,"run",return_value=SimpleNamespace(stdout=raw)):
            server, = snap.snapshot()
        self.assertEqual(server.package, "git")
        self.assertTrue(server.partial)

    def test_unlabeled_cli_retains_individual_measurements(self):
        status, out, err = invoke(self.rows, "--duplicates", "--json")
        self.assertEqual((status, err), (0, ""))
        result = json.loads(out)["comparison"]
        self.assertEqual([row["resident_mib"] for row in result["rows"]], [1, 1])
        self.assertIsNone(result["extra_resident_mib"])
        self.assertIsNone(result["extra_commit_mib"])
        self.assertIn("2 matching launches, registration unknown", invoke(self.rows, "--duplicates")[1])

    def test_complete_shared_http_measurement(self):
        rows = [replace(plugin(2, 1), http=True)]
        result = diagnose.report(rows, resident=lambda p: MIB)
        self.assertFalse(result["partial"])
        self.assertEqual(result["comparison"]["estimated_sets"], 0)

    def test_partial_set_does_not_contribute(self):
        rows = self.rows + [plugin(5, 1, "second"), plugin(6, 3, "second")]
        result = compare(rows, {2:MIB, 4:MIB, 5:MIB})
        self.assertEqual((result["estimated_sets"], result["repeated_sets"]), (1, 2))
        self.assertEqual(result["extra_resident_mib"], 1)

    def test_role_evidence(self):
        import re
        self.assertRegex('"C:\\example folder\\client.exe" --type=renderer --more', snap.HELPER)
        self.assertIsNone(re.search(snap.HELPER, 'client.exe "prompt --type=utility"'))
        for tick, role, owner in ((20, True, "codex"), (20, False, "claude"),
                                  (0, False, "unknown"), (10, False, "unknown")):
            raw = json.dumps([2, 1, 20, "claude.exe", 100, 100, True, None, 20, tick, role]).encode()
            with patch.object(snap.os,"name","nt"), patch.dict(snap.os.environ, SystemRoot="synthetic"), \
                    patch.object(snap.subprocess,"run",return_value=SimpleNamespace(stdout=raw)):
                middle, = snap.snapshot()
            rows = [proc(1, client="codex"), middle, plugin(3, 2)]
            group, = diagnose.report(rows)["groups"]
            self.assertEqual(group["client"], owner)
            self.assertEqual(group["partial"], owner == "unknown")

    def test_unsupported_cli(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from platformctl import __main__
        out, err = io.StringIO(), io.StringIO()
        with patch.object(snap.os,"name","posix"), redirect_stdout(out), redirect_stderr(err):
            status = __main__.main(["diagnose-mcp", "--duplicates", "--json"])
        self.assertEqual((status, out.getvalue(), err.getvalue()),
                         (1, "", "error: diagnose-mcp requires Windows\n"))

    def test_cli_and_legacy_json(self):
        labels = json.dumps({diagnose.reference(self.rows[i]):"plugin" for i in (1, 3)})
        status, out, err = invoke(self.rows, "--duplicates", "--json", "--sources", labels=labels)
        self.assertEqual((status, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["schema"], 2)
        self.assertEqual(result["comparison"]["extra_resident_mib"], 1)
        self.assertEqual(len(result["groups"]), 2)
        self.assertNotIn("launch", result["groups"][0])
        self.assertNotIn("synthetic-private", out)
        legacy = json.loads(invoke(self.rows, "--json")[1])
        self.assertEqual(legacy["schema"], 1)
        self.assertNotIn("comparison", legacy)
        text = invoke(self.rows, "--duplicates", "--sources", labels=labels)[1]
        self.assertIn("Repeated sets 1, measured sets 1", text)
        self.assertIn("extra private RAM 1.0 MiB", text)
        self.assertNotIn("Client Session Instances", text)


class ResidentTest(unittest.TestCase):
    def test_lifetime_and_missing_counters(self):
        p = proc(3, file_time=30)
        closed = []

        def started(handle, time, *_):
            ctypes.cast(time, ctypes.POINTER(ctypes.c_uint64))[0] = 39
            return True

        def memory(handle, addr, size):
            counters = ctypes.cast(addr, ctypes.POINTER(mcp_resident.Counters)).contents
            counters.working = 1024
            counters.private_working = 256
            return True

        api = SimpleNamespace(OpenProcess=lambda *_: 5, GetProcessTimes=started,
                              K32GetProcessMemoryInfo=memory, CloseHandle=closed.append)
        self.assertEqual(mcp_resident.read_private(p, api), 256)
        self.assertIsNone(mcp_resident.read_private(replace(p, file_time=40), api))
        def short(handle, addr, size):
            memory(handle, addr, size)
            ctypes.cast(addr, ctypes.POINTER(mcp_resident.Counters)).contents.cb = size - 8
            return True

        def inflated(handle, addr, size):
            memory(handle, addr, size)
            ctypes.cast(addr, ctypes.POINTER(mcp_resident.Counters)).contents.private_working = 2048
            return True

        for read in (short, inflated, lambda *_: False):
            api.K32GetProcessMemoryInfo = read
            rows = [proc(1, client="claude"), replace(plugin(2, 1), file_time=30),
                    replace(plugin(3, 1), file_time=30)]
            labels = {diagnose.reference(item): "plugin" for item in rows[1:]}
            result = diagnose.report(rows, labels, resident=lambda item: mcp_resident.read_private(item, api))
            self.assertTrue(result["partial"])
            self.assertIsNone(result["comparison"]["extra_resident_mib"])
        self.assertEqual(closed, [5]*8)
        closed.clear()
        api.K32GetProcessMemoryInfo = lambda *_: True
        self.assertIsNone(mcp_resident.read_private(p, api))
        api.GetProcessTimes = lambda *_: False
        self.assertIsNone(mcp_resident.read_private(p, api))
        api.OpenProcess = lambda *_: None
        self.assertIsNone(mcp_resident.read_private(p, api))
        self.assertEqual(closed, [5]*2)
        with patch.object(mcp_resident.os, "name", "posix"):
            self.assertIsNone(mcp_resident.reader()(p))
