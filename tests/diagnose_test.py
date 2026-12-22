"""Synthetic diagnostics. No live sessions, client configuration or network access."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from platformctl import __main__, diagnose as d, mcp_snapshot as snap
from platformctl.common import Invalid


def proc(pid, parent=0, **extra):
    return snap.Process(pid, parent, pid * 10, 2 * d.MIB, d.MIB, **extra)


def family(pid):
    return [proc(pid, client="codex"), proc(pid+1, pid, package="memory", version="1.2.3", wrapper=True),
            proc(pid+2, pid+1, package="memory"), proc(pid+3, pid+2)]


def invoke(rows, *args, labels="", observer=1000000):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(d.mcp_resident, "reader", return_value=lambda p: d.MIB), \
            patch.object(d.os, "getpid", return_value=observer), \
            patch.object(d, "snapshot", return_value=rows), patch("sys.stdin", io.StringIO(labels)), \
            redirect_stdout(out), redirect_stderr(err):
        try:
            status = __main__.main(["diagnose-mcp", *args])
        except SystemExit as exc:
            status = exc.code
    return status, out.getvalue(), err.getvalue()


class AccountingTest(unittest.TestCase):
    def test_two_sessions_and_a_shared_backend(self):
        rows = family(1)+family(10)
        pair = d.report(rows)
        self.assertEqual(pair["totals"], dict(instances=2, processes=6, private_mib=12, working_mib=6))
        self.assertFalse(pair["partial"])
        self.assertEqual(len({g["session"] for g in pair["groups"]}), 2)
        for group in pair["groups"]:
            self.assertEqual((group["version"], group["source"], group["action"]), ("1.2.3", "unknown", "isolate"))
        rows += [proc(40, package="proxy", http=True), proc(41, 40)]
        data = d.report(rows)
        self.assertEqual(data, d.report(rows[::-1]))
        self.assertEqual(data["totals"]["processes"], 8)
        http, = [g for g in data["groups"] if g["client"] == "shared"]
        self.assertEqual((http["processes"], http["session"], http["action"]), (2, None, "review"))
        self.assertEqual([s["instances"] for s in data["sessions"]], [1, 1])

    def test_new_old_and_unobservable_clients(self):
        older = family(1) + [proc(10, client="claude"), proc(11, 10, package="time")]
        before = d.report(older)
        after = d.report(older + [proc(30, client="codex"), proc(40, client="codex", partial=True)])
        self.assertEqual(before["groups"], after["groups"])
        counts = {s["session"]:s["instances"] for s in after["sessions"]}
        self.assertEqual([counts[d.reference(proc(i))] for i in [1, 10, 30, 40]], [1, 1, 0, None])
        self.assertTrue(after["partial"])

    def test_forty_sessions(self):
        rows = [p for i in range(40) for p in family(10*i+1)]
        status, output, error = invoke(rows, "--json")
        self.assertEqual((status, error), (0, ""))
        result = json.loads(output)
        self.assertEqual(result["totals"], dict(instances=40, processes=120, private_mib=240, working_mib=120))
        self.assertEqual(len(result["sessions"]), 40)
        self.assertEqual(len({g["instance"] for g in result["groups"]}), 40)

    def test_ownership_uncertain_on_reuse_equal_start_or_absent_parent(self):
        for start in [0,20,30]:
            result = d.report([replace(proc(1, client="ada"), start=start), proc(2, 1, package="git")])
            self.assertTrue(result["partial"])
            self.assertIsNone(result["sessions"][0]["instances"])
            self.assertEqual(result["groups"][0]["client"], "unknown")
        self.assertTrue(d.report([proc(5, 1, package="git")])["partial"])
        with self.assertRaisesRegex(Invalid, "duplicate process"):
            d.report([proc(2), proc(2)])

    def test_wrapper_shell_and_separate_servers(self):
        rows = [proc(1, client="ada"), proc(2, 1, wrapper=True), proc(3, 2, package="git"),
                proc(4, 3), proc(5, 1, package="git")]
        self.assertEqual(d.report(rows)["totals"]["processes"], 4)
        self.assertEqual(d.report(rows)["totals"]["instances"], 2)

    def test_one_launcher_with_a_helper_and_a_marked_child(self):
        rows = family(1)+[proc(8, 2)]
        self.assertEqual(d.report(rows)["totals"]["instances"], 1)
        self.assertEqual(d.report(rows)["totals"]["processes"], 4)

    def test_supported_client_with_unknown_launch_or_no_access(self):
        for p in (proc(2, 1, unclassified=True), proc(2, 1, partial=True)):
            data = d.report([proc(1, client="codex"), p])
            self.assertTrue(data["partial"])
            self.assertIsNone(data["sessions"][0]["instances"])

    def test_table_matches_json_even_for_an_exited_helper(self):
        rows = family(1)
        rows[-1] = replace(rows[-1], private=None, working=None, partial=True)
        data = json.loads(invoke(rows, "--json")[1])
        self.assertEqual(data["schema"], 1)
        self.assertEqual(data["totals"], dict(instances=1, processes=3, private_mib=None, working_mib=None))
        self.assertTrue(data["partial"])
        self.assertTrue(data["sessions"][0]["partial"])
        text = invoke(rows)[1]
        self.assertIn("Total instances 1 | Processes PrivateMiB WorkingMiB 3 ? ?", text)
        self.assertIn("memory 1.2.3 codex", text)
        self.assertIn("Partial measurements", text)

    def test_sources_are_explicit_and_never_combine_scopes(self):
        rows = [p for i in range(6) for p in family(10*i+1)]
        names = ["user", "project", "project", "plugin", "plugin-inline", "plugin-synced"]
        labels = dict(zip([g["instance"] for g in d.report(rows)["groups"]], names))
        status, output, err = invoke(rows, "--json", "--sources", labels=json.dumps(labels))
        self.assertEqual((status,err), (0,""))
        groups = json.loads(output)["groups"]
        self.assertEqual([g["source"] for g in groups], names)
        self.assertEqual([g["action"] for g in groups].count("compare"), 2)
        self.assertEqual(len({g["session"] for g in groups}), 6)

    def test_reject_arbitrary_input_without_echo(self):
        for bad in ['{"sensitive":"project"}', '{"sensitive":"user","sensitive":"project"}',
                    '{"sensitive":{"secret":"sensitive"}}', 'sensitive', '[]']:
            status, out, err = invoke(family(1), "--sources", labels=bad)
            self.assertEqual((status,out), (1,""))
            self.assertNotIn("sensitive",err)
        self.assertEqual(invoke([], "--private-synthetic"), (1,"","error: check the options with diagnose-mcp --help\n"))



    def test_siblings_below_intermediate_shell(self):
        rows = [proc(1, client="codex"), proc(2, 1, package="git", wrapper=True),
                proc(3, 2, wrapper=True), proc(4, 3, package="git"), proc(5, 3)]
        data = d.report(rows)
        self.assertEqual(data["totals"], dict(instances=1, processes=4, private_mib=8, working_mib=4))
        pair = d.report(rows + [proc(6, 3, package="git")])
        self.assertEqual(pair["totals"]["instances"], 2)
        self.assertTrue(pair["partial"])

    def test_replacement_invalidates_wrapper_annotation(self):
        for label in ("","git"):
            base = [proc(1, client="codex"), proc(2, 1, wrapper=True, package=label)]
            first = d.report(base + [proc(3, 2, package="git")])["groups"][0]["instance"]
            after = base + [proc(4, 2, package="git")]
            self.assertNotEqual(first, d.report(after)["groups"][0]["instance"])
            with self.assertRaisesRegex(Invalid, "current instance"):
                d.report(after, {first:"project"})

    def test_missing_observer_start_preserves_uncertain_child(self):
        rows = [replace(proc(1), start=0), proc(2, 1, package="git"), proc(3, 2)]
        result = d.report(rows, observer=1)
        self.assertEqual(result["totals"]["processes"], 2)
        self.assertTrue(result["partial"])
        self.assertEqual(result["groups"][0]["client"], "unknown")

    def test_fixture_pid_collision_and_explicit_cli_observer(self):
        rows = family(1)+[proc(10, client="codex"), proc(11, 10, unclassified=True), proc(12, 11)]
        with patch.object(d.os,"getpid",return_value=1):
            self.assertEqual(json.loads(invoke(rows, "--json")[1])["totals"]["instances"], 1)
        data = json.loads(invoke(rows, "--json", observer=11)[1])
        self.assertEqual(sorted(s["instances"] for s in data["sessions"]), [0,1])
        self.assertFalse(data["partial"])

    def test_observer_does_not_obscure_a_fresh_session(self):
        rows = family(1)+[proc(10, client="codex"), proc(11, 10, unclassified=True), proc(12, 11, partial=True)]
        data = d.report(rows, observer=11)
        self.assertEqual(sorted(s["instances"] for s in data["sessions"]), [0,1])
        self.assertFalse(data["partial"])

class SnapshotTest(unittest.TestCase):
    def test_launch_forms_and_sensitive_arguments(self):
        args = ["node", "C:\\synthetic\\node_modules\\@playwright\\mcp\\cli.js", "--header", "synthetic-private"]
        fields = snap.classify("node.exe",args)
        self.assertEqual(fields["package"],"playwright")
        result = invoke([proc(1, client="code"), proc(2, 1, **fields)], "--json")[1]
        self.assertNotIn("synthetic",result)
        self.assertNotIn("package",snap.classify("node.exe",["node","notes.js","mcp-server-git"]))
        self.assertEqual(snap.classify("python.exe",["python","-m","mcp_server_git"])["package"],"git")
        npm = snap.classify("node.exe",["node","npx-cli.js","-y","@playwright/mcp@1.2.3"])
        self.assertTrue(npm["wrapper"])
        self.assertEqual(npm["version"],"1.2.3")
        self.assertTrue(snap.classify("uvx.exe",["uvx","mcp-server-time","--transport","http"])["http"])
        self.assertTrue(snap.classify("node.exe",[])["partial"])

    def test_windows_package_filter(self):
        target = r"C:\synthetic\node_modules\@modelcontextprotocol\server-memory\dist\index.js"
        self.assertRegex("node "+target, snap.MARKERS)
        self.assertIn(snap.MARKERS, snap.QUERY)
        self.assertEqual(snap.classify("node.exe", ["node",target])["package"], "memory")

    def test_direct_runtime_and_http(self):
        self.assertEqual(snap.classify("docker.exe", ["docker","mcp","gateway","run"])["package"],
                         "docker-mcp-gateway")
        self.assertNotIn("package", snap.classify("docker.exe", ["docker","image","ls"]))
        self.assertTrue(snap.classify("mcp-proxy.exe", ["mcp-proxy", "--transport=http"])["http"])
        self.assertTrue(snap.classify("node.exe", ["node","unknown.js"])["unclassified"])

    def test_snapshot_and_disappearance(self):
        records = [[10, 9, 100, "codex.exe", 100, 100, True, None, 100, 100, False],
                   [11, 10, 110, "mcp-server-git.exe", 100, 100, False, None, 110, 0, False]]
        raw = b"\n".join(json.dumps(row).encode() for row in records)
        with patch.object(snap.os,"name","nt"), patch.dict(snap.os.environ, SystemRoot="synthetic"), \
                patch.object(snap.subprocess,"run",return_value=subprocess.CompletedProcess([],0,raw)) as run:
            data = d.report(snap.snapshot())
            self.assertIsNone(data["totals"]["private_mib"])
            self.assertTrue(data["partial"])
            self.assertEqual(run.call_count,1)
            self.assertNotIn("shell",run.call_args.kwargs)

    def test_clean_errors(self):
        with patch.object(snap.os,"name","posix"), self.assertRaisesRegex(Invalid,"requires Windows"):
            snap.snapshot()
        with patch.object(snap.os,"name","nt"), patch.dict(snap.os.environ, SystemRoot="synthetic"), \
                patch.object(snap.subprocess,"run",side_effect=OSError("sensitive")), \
                self.assertRaisesRegex(Invalid,"^diagnose-mcp could not read local Windows process metadata$"):
            snap.snapshot()
