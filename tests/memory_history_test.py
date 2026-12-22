"""Synthetic Windows counter and foreground stream checks."""
from contextlib import redirect_stderr, redirect_stdout
import ctypes
from datetime import datetime
import io
import json
import subprocess
import sys
import unittest
from unittest.mock import Mock, call, patch

from platformctl import __main__, memory_history as history, mcp_snapshot as snap
from platformctl.common import Invalid


def invoke(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            status = __main__.main(["memory-history", *args])
        except SystemExit as exc:
            status = exc.code
    return status, out.getvalue(), err.getvalue()


class CountersTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows SDK ABI")
    def test_windows_layout(self):
        # DWORD cb, ten SIZE_T counters, then three DWORD counts.
        width = ctypes.sizeof(ctypes.c_void_p)
        self.assertEqual(ctypes.sizeof(history.Performance), {4: 56, 8: 104}[width])
        self.assertEqual(history.Performance.cb.offset, 0)
        names = ("commit", "limit", "peak", "physical", "available", "cache",
                 "kernel", "paged", "nonpaged", "page_size")
        for index, name in enumerate(names, 1):
            field = getattr(history.Performance, name)
            self.assertEqual((field.offset, field.size), (width * index, width))
        for index, name in enumerate(("handles", "processes", "threads")):
            field = getattr(history.Performance, name)
            self.assertEqual((field.offset, field.size), (11 * width + index * 4, 4))

    def test_native_order_page_size_and_large_values(self):
        peak = 2 ** 35 if ctypes.sizeof(ctypes.c_void_p) == 8 else 2 ** 31

        def read(pointer, size):
            self.assertEqual(size, ctypes.sizeof(history.Performance))
            info = ctypes.cast(pointer, ctypes.POINTER(history.Performance)).contents
            self.assertEqual(info.cb, size)
            for i, (name, _) in enumerate(info._fields_[1:11], start=1):
                setattr(info, name, 8192 if name == "page_size" else i * 128)
            info.peak = peak
            return 1

        api = Mock()
        api.K32GetPerformanceInfo.side_effect = read
        with patch.object(history.c, "WinDLL", create=True, return_value=api), patch.object(history.os, "name", "nt"):
            self.assertEqual(history.system_memory(), dict(commit_mib=1, limit_mib=2, peak_mib=peak / 128,
                                                          physical_mib=4, available_mib=5, paged_mib=8, nonpaged_mib=9))

    def test_missing_counters_and_other_systems(self):
        with patch.object(history.os, "name", "posix"):
            self.assertEqual(invoke("--samples", "1"), (1, "", "error: memory-history requires Windows\n"))
        with patch.object(history.c, "WinDLL", create=True) as load, patch.object(history.os, "name", "nt"):
            for value in (0, 1):  # failure, then success without usable data
                load.return_value.K32GetPerformanceInfo.return_value = value
                with self.assertRaises(Invalid):
                    history.system_memory()
            load.side_effect = OSError("private")
            self.assertEqual(invoke("--samples", "1"),
                             (1, "", "error: memory-history could not read Windows memory counters\n"))


class HistoryTest(unittest.TestCase):
    def test_cli_stream_timing_flush_and_changes(self):
        system = [{"commit_mib": value} for value in (23, 30, 20)]
        system_read = Mock(side_effect=system)
        output = io.StringIO()
        mib = history.diagnose.MIB
        owner = snap.Process(1, 0, 1, mib, mib, client="code", category="code")
        server = snap.Process(2, 1, 2, 3 * mib, 2 * mib, package="memory", category="node")
        child = snap.Process(3, 2, 3, 2 * mib, mib, category="other")
        with patch.object(history, "system_memory", system_read), \
                patch.object(history.diagnose, "snapshot", side_effect=[[owner, server, child], [owner], [owner]]), \
                patch.object(history.os, "getpid", return_value=100), \
                patch.object(output, "flush") as flush, redirect_stdout(output), \
                patch.object(history.time, "sleep") as sleep:
            sleep.side_effect = lambda _: self.assertEqual(flush.call_count, system_read.call_count)
            self.assertEqual(__main__.main(["memory-history", "--samples", "3", "--interval", "5"]), 0)
            self.assertEqual(flush.call_count, 3)
            self.assertEqual(sleep.call_args_list, [call(5), call(5)])
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["system"] for row in rows], system)
        self.assertEqual([row["sample"] for row in rows], [1, 2, 3])
        first = rows[0]
        self.assertEqual(set(first), {"schema", "sample", "utc", "system", "mcp", "categories"})
        self.assertEqual(first["schema"], 1)
        self.assertEqual(datetime.fromisoformat(first["utc"]).utcoffset().total_seconds(), 0)
        self.assertEqual(first["mcp"], dict(instances=1, processes=2, private_mib=5, working_mib=3, partial=False))
        self.assertEqual(first["categories"]["node"]["private_mib"], 3)
        self.assertEqual(rows[1]["mcp"]["instances"], 0)
        self.assertNotIn("node", rows[1]["categories"])

    def test_fixed_labels_missing_rows_and_redaction(self):
        for exe, label in (("VmmemWSL", "vmmem"), ("Vmmem", "vmmem"), ("msedge.exe", "browser"),
                           ("javaw.exe", "jvm"), ("msedgewebview2.exe", "webview"), ("dotnet.exe", "dotnet"),
                           ("private.exe", "other"), ("PYTHON.EXE", "python")):
            self.assertEqual(snap.category(exe), label)
        records = [
            [456789, 0, 100, "private.exe", 1048576, 0, True, None, 100, 0, False],
            [456790, 0, 100, "other-private.exe", 1, 2, False, None, 100, 0, False],
            [456791, 0, 100, "node.exe", None, 0, True, "private arguments", 100, 0, False],
        ]
        raw = b"\n".join(json.dumps(row).encode() for row in records)
        with patch.object(snap.os, "name", "nt"), patch.dict(snap.os.environ, SystemRoot="synthetic"), \
                patch.object(snap, "split_windows", return_value=["node", "@playwright/mcp", "private"]), \
                patch.object(snap.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, raw)), \
                patch.object(history, "system_memory", return_value={}):
            with patch.object(history, "datetime") as clock:
                clock.now.return_value = datetime.fromisoformat("2026-01-01T10:00:00.456789+00:00")
                row = history.sample(1)
        self.assertEqual(row["categories"], {
            "node": dict(processes=0, missing=1, private_mib=None, working_mib=None),
            "other": dict(processes=1, missing=1, private_mib=1, working_mib=0)})
        self.assertTrue(row["mcp"]["partial"])
        self.assertIsNone(row["mcp"]["private_mib"])
        self.assertIn("456789", row.pop("utc"))
        self.assertEqual(set(row["mcp"]), {"instances", "processes", "private_mib", "working_mib", "partial"})
        self.assertNotRegex(json.dumps(row), "45678|45679|private[. ]|arguments|synthetic|session|playwright")

    def test_bad_arguments_never_touch_windows(self):
        with patch.object(history, "system_memory") as read:
            for args in (["--samples", "1", "--interval", "private"], [],
                         ["--sam", "1"], ["--samples", "private"], ["--samples", "0"],
                         ["--samples", "1441"], ["--samples", "1", "--interval", "4"],
                         ["--samples", "1", "--interval", "61"], ["--samples", "2", "--private"]):
                status, out, err = invoke(*args)
                self.assertEqual((status, out, err.count("\n")), (1, "", 1))
                if args[-1:] in (["0"], ["1441"], ["4"], ["61"]):
                    self.assertEqual(err, "error: memory-history needs 1 to 1440 samples and an interval of 5 to 60 seconds\n")
                else:
                    self.assertEqual(err, "error: check the options with memory-history --help\n")
            read.assert_not_called()

    def test_helpers_count_in_categories_and_sampler_is_excluded_from_mcp(self):
        mib = history.diagnose.MIB
        records = [
            [1, 0, 10, "Code.exe", mib, mib, True, None, 10, 10, False],
            [2, 1, 20, "Code.exe", mib, mib, True, None, 20, 20, True],
            [3, 2, 30, "mcp-server-git.exe", mib, mib, True, None, 30, 0, False],
            [4, 1, 40, "python.exe", mib, mib, True, None, 40, 0, False],
            [5, 4, 50, "mcp-server-git.exe", mib, mib, True, None, 50, 0, False],
        ]
        raw = b"\n".join(json.dumps(row).encode() for row in records)
        with patch.object(snap.os, "name", "nt"), patch.dict(snap.os.environ, SystemRoot="synthetic"), \
                patch.object(snap.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, raw)), \
                patch.object(history, "system_memory", return_value={}), patch.object(history.os, "getpid", return_value=4):
            captured = snap.snapshot()
            self.assertEqual([p.client for p in captured[:2]], ["code", ""])
            with patch.object(history.diagnose, "snapshot", return_value=captured):
                status, out, err = invoke("--samples", "1")
        self.assertEqual((status, err), (0, ""))
        row = json.loads(out)
        self.assertEqual(row["mcp"]["instances"], 1)
        self.assertEqual(row["mcp"]["private_mib"], 1)
        self.assertEqual(row["categories"]["code"]["processes"], 2)
        self.assertEqual(row["categories"]["python"]["processes"], 1)
        self.assertEqual(row["categories"]["other"]["processes"], 2)

    def test_real_sampling_path_handles_interrupted_sleep_and_collector_failure(self):
        owner = snap.Process(1, 0, 10, 0, 0, client="code")
        for interrupt in (True, False):
            with patch.object(history, "system_memory", return_value={}), \
                    patch.object(history.time, "sleep", side_effect=KeyboardInterrupt if interrupt else None), \
                    patch.object(history.diagnose, "snapshot", side_effect=[[owner], Invalid("no data")]) as read:
                status, out, err = invoke("--samples", "3", "--interval", "60")
            self.assertEqual(json.loads(out)["sample"], 1)
            self.assertEqual((status, err, read.call_count), (130, "", 1) if interrupt else (1, "error: no data\n", 2))

    def test_write_and_flush_failure(self):
        for fail in ("write", "flush"):
            out, err = io.StringIO(), io.StringIO()
            calls = 0

            def write(data):
                if calls and fail == "write":
                    raise OSError("private destination")
                return io.StringIO.write(out, data)

            def flush():
                nonlocal calls
                calls += 1
                if calls == 2 and fail == "flush":
                    raise OSError("private destination")

            with patch.object(out, "write", write), patch.object(out, "flush", flush), \
                    patch.object(history, "sample", side_effect=lambda i: {"sample": i}) as sample, \
                    patch.object(history.time, "sleep"), redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(__main__.main(["memory-history", "--samples", "3"]), 1)
            self.assertEqual(json.loads(out.getvalue().splitlines()[0]), {"sample": 1})
            self.assertEqual(err.getvalue(), "error: memory-history could not write the sample\n")
            self.assertEqual(sample.call_count, 2)

    def test_closed_pipe_at_interpreter_exit(self):
        code = """
import os
from platformctl import __main__, memory_history
reader, writer = os.pipe()
os.close(reader)
os.dup2(writer, 1)
os.close(writer)
memory_history.sample = lambda i: {}
raise SystemExit(__main__.main(["memory-history", "--samples", "1"]))
"""
        result = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=15)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", "error: memory-history could not write the sample\n"))

    def test_interruption_and_later_failure_preserve_previous_line(self):
        for error, code in ((KeyboardInterrupt(), 130), (Invalid("no sample"), 1)):
            with patch.object(history.time, "sleep") as sleep, patch.object(history, "sample", side_effect=[{}, error]):
                status, out, err = invoke("--samples", "1440")
                self.assertEqual((status, out), (code, "{}\n"))
                self.assertEqual(err, "" if code == 130 else "error: no sample\n")
                sleep.assert_called_once_with(30)
