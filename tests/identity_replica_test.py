"""modules/identity/admin/replica.py against a fake cluster: a rebuild deletes the replica's
volume claim and pod only when it is the cluster's one replica, neither primary, not streaming, and
fenced with its PostgreSQL stopped; it lifts only the fence it set, whatever happens."""
import importlib.util
import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "replica", os.path.join(ROOT, "modules", "identity", "admin", "replica.py"))
replica = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replica)


class FakeCluster:
    """Answers the tool's kubectl calls from its state and records them."""

    def __init__(self):
        self.primary = self.target = "keycloak-db-1"
        self.roles = {"keycloak-db-1": "primary", "keycloak-db-2": "replica"}
        self.fence = ""
        self.answers = {"keycloak-db-1": "f|0", "keycloak-db-2": "t|0"}  # None: does not answer
        self.stops_after = 2     # pg_ctl status calls until the fenced PostgreSQL has stopped
        self.on_fence = None     # called once the fence is set (a promotion starting, say)
        self.fail = set()        # verbs that fail
        self.calls = []

    def __call__(self, args, check=True):
        self.calls.append(args)
        verb = args[0]
        if verb in self.fail:
            return self.done(1, "", f"{verb} refused", check, args)
        if args[:2] == ["get", "cluster"]:
            meta = {"annotations": {replica.FENCE: self.fence}} if self.fence else {}
            body = {"metadata": meta, "status": {"currentPrimary": self.primary, "targetPrimary": self.target}}
            return self.done(0, json.dumps(body))
        if args[:2] == ["get", "pods"]:
            items = [{"metadata": {"name": n, "labels": {replica.ROLE: r}}} for n, r in self.roles.items()]
            return self.done(0, json.dumps({"items": items}))
        if verb == "exec" and "psql" in args:
            answer = self.answers.get(args[1])
            return self.done(1, "", "no", check, args) if answer is None else self.done(0, answer + "\n")
        if verb == "exec" and "pg_ctl" in args:
            self.stops_after -= 1
            return self.done(3 if self.stops_after <= 0 else 0, "")
        if verb == "annotate":
            if args[-1].endswith("-"):
                self.fence = ""
            elif self.fence:
                return self.done(1, "", "already has a value", check, args)
            else:
                self.fence = args[-1].split("=", 1)[1]
                if self.on_fence:
                    self.on_fence(self)
            return self.done(0, "")
        if verb == "delete":
            return self.done(0, "")
        raise AssertionError(f"unexpected kubectl {args}")

    @staticmethod
    def done(code, stdout, stderr="", check=False, args=()):
        if check and code != 0:
            raise replica.Failed(f"kubectl {' '.join(args)}: {stderr}")
        return subprocess.CompletedProcess(list(args), code, stdout=stdout, stderr=stderr)

    def verbs(self):
        return [a[0] if a[0] not in ("get", "exec") else None for a in self.calls]

    def deleted(self):
        return [a for a in self.calls if a[0] == "delete"]


def rebuild(cluster, name="keycloak-db-2", **kw):
    lines = []
    try:
        replica.rebuild(cluster, lines.append, name, sleep=lambda s: None, **kw)
        return None, lines
    except replica.Failed as e:
        return str(e), lines


class RebuildTest(unittest.TestCase):
    def test_a_replica_that_lost_its_slot_is_rebuilt_and_the_fence_lifted(self):
        c = FakeCluster()
        error, lines = rebuild(c)
        self.assertIsNone(error)
        self.assertEqual(c.deleted(), [["delete", "pvc/keycloak-db-2", "pod/keycloak-db-2"]])
        self.assertEqual([v for v in c.verbs() if v], ["annotate", "delete", "annotate"])
        self.assertEqual(c.calls[[a[0] for a in c.calls].index("annotate")],
                         ["annotate", "cluster", "keycloak-db", 'cnpg.io/fencedInstances=["keycloak-db-2"]'])
        self.assertEqual(c.fence, "")
        self.assertEqual(lines[-1], "fence lifted")

    def test_it_waits_for_postgresql_to_stop_before_deleting(self):
        c = FakeCluster()
        c.stops_after = 4
        rebuild(c)
        pg_ctl = [i for i, a in enumerate(c.calls) if "pg_ctl" in a]
        self.assertEqual(len(pg_ctl), 4)
        self.assertLess(pg_ctl[-1], c.calls.index(c.deleted()[0]))

    def test_it_deletes_nothing_when_postgresql_does_not_stop(self):
        c = FakeCluster()
        c.stops_after = 1000
        error, lines = rebuild(c, wait=20, every=5)
        self.assertEqual(error, "keycloak-db-2's PostgreSQL did not stop within 20 seconds: nothing deleted")
        self.assertEqual(c.deleted(), [])
        self.assertEqual(c.fence, "")

    def test_a_promotion_that_starts_while_it_is_fenced_stops_the_rebuild(self):
        for field in ("primary", "target"):
            c = FakeCluster()
            c.on_fence = lambda cl, f=field: setattr(cl, f, "keycloak-db-2")
            error, _ = rebuild(c)
            self.assertEqual(error, "keycloak-db-2 is the current or target primary: nothing deleted")
            self.assertEqual(c.deleted(), [])
            self.assertEqual(c.fence, "")

    def test_it_refuses_before_fencing(self):
        cases = {
            "the primary": (lambda c: None, "keycloak-db-1",
                            "keycloak-db-1 is not the cluster's one replica (replicas: keycloak-db-2)"),
            "the target primary": (lambda c: setattr(c, "target", "keycloak-db-2"), "keycloak-db-2",
                                   "keycloak-db-2 is the current or target primary: nothing deleted"),
            "no primary known": (lambda c: setattr(c, "primary", ""), "keycloak-db-2",
                                 "the cluster names no current or target primary (current '', target "
                                 "'keycloak-db-1'): nothing deleted"),
            "two replicas": (lambda c: c.roles.update({"keycloak-db-3": "replica"}), "keycloak-db-2",
                             "keycloak-db-2 is not the cluster's one replica (replicas: keycloak-db-2, keycloak-db-3)"),
            "another pod": (lambda c: None, "keycloak-db-9",
                            "keycloak-db-9 is not the cluster's one replica (replicas: keycloak-db-2)"),
            "a fence already set": (lambda c: setattr(c, "fence", '["*"]'), "keycloak-db-2",
                                    'the cluster already has a fence (["*"]): lift it or finish that work first'),
            "a streaming replica": (lambda c: c.answers.update({"keycloak-db-2": "t|1"}), "keycloak-db-2",
                                    "keycloak-db-2 streams from the primary: it needs no rebuild"),
            "not in recovery": (lambda c: c.answers.update({"keycloak-db-2": "f|0"}), "keycloak-db-2",
                                "keycloak-db-2 is not in recovery: it needs no rebuild"),
        }
        for what, (change, name, message) in cases.items():
            with self.subTest(what):
                c = FakeCluster()
                change(c)
                fence = c.fence
                error, _ = rebuild(c, name)
                self.assertEqual(error, message)
                self.assertNotIn("annotate", c.verbs())
                self.assertEqual(c.deleted(), [])
                self.assertEqual(c.fence, fence)

    def test_a_replica_whose_postgresql_does_not_answer_can_be_rebuilt(self):
        c = FakeCluster()
        c.answers["keycloak-db-2"] = None
        error, _ = rebuild(c)
        self.assertIsNone(error)
        self.assertEqual(len(c.deleted()), 1)

    def test_a_fence_set_meanwhile_is_neither_replaced_nor_lifted(self):
        c = FakeCluster()
        real = c.__call__

        def racing(args, check=True):
            if args[0] == "annotate" and not args[-1].endswith("-"):
                c.fence = '["*"]'
            return real(args, check)
        error, _ = rebuild(racing)
        self.assertEqual(error, "kubectl annotate cluster keycloak-db cnpg.io/fencedInstances=[\"keycloak-db-2\"]: "
                                "already has a value")
        self.assertEqual(c.fence, '["*"]')
        self.assertEqual(c.deleted(), [])

    def test_a_fence_changed_while_it_runs_is_left_as_it_is(self):
        c = FakeCluster()
        c.on_fence = lambda cl: setattr(cl, "fence", '["keycloak-db-2","keycloak-db-1"]')
        error, lines = rebuild(c)
        self.assertIsNone(error)
        self.assertEqual(c.fence, '["keycloak-db-2","keycloak-db-1"]')
        self.assertEqual(lines[-1], 'the fence changed while this ran (["keycloak-db-2","keycloak-db-1"]); left as it is')

    def test_a_failed_delete_fails_the_rebuild_after_lifting_the_fence(self):
        c = FakeCluster()
        c.fail = {"delete"}
        error, lines = rebuild(c)
        self.assertEqual(error, "kubectl delete pvc/keycloak-db-2 pod/keycloak-db-2: delete refused")
        self.assertEqual(c.fence, "")
        self.assertEqual(lines[-1], "fence lifted")

    def test_a_fence_that_cannot_be_lifted_says_how_and_fails(self):
        c = FakeCluster()
        real = c.__call__

        def no_unfence(args, check=True):
            if args[0] == "annotate" and args[-1].endswith("-"):
                return FakeCluster.done(1, "", "forbidden", check, args)
            return real(args, check)
        error, lines = rebuild(no_unfence)
        self.assertEqual(error, "kubectl annotate cluster keycloak-db cnpg.io/fencedInstances-: forbidden")
        self.assertIn("kubectl -n keycloak annotate cluster keycloak-db cnpg.io/fencedInstances-", lines[-1])
        self.assertEqual(len(c.deleted()), 1)


class CheckAndMainTest(unittest.TestCase):
    def test_check_reports_each_instance_and_changes_nothing(self):
        c = FakeCluster()
        c.answers["keycloak-db-2"] = None
        lines = []
        replica.check(c, lines.append)
        self.assertEqual(lines, [
            "primary: keycloak-db-1 (target keycloak-db-1)",
            "keycloak-db-1: primary; in recovery no, streaming receivers 0",
            "keycloak-db-2: replica; PostgreSQL does not answer",
            "fence: none",
        ])
        self.assertEqual([v for v in c.verbs() if v], [])

    def test_main_runs_kubectl_in_the_identity_namespace_and_reports_a_failure(self):
        done = subprocess.CompletedProcess([], 1, stdout="", stderr="connection refused")
        err = io.StringIO()
        with mock.patch.object(replica.subprocess, "run", return_value=done) as run, redirect_stderr(err):
            self.assertEqual(replica.main(["--context", "lab", "check"]), 1)
        self.assertEqual(run.call_args.args[0][:5], ["kubectl", "--context", "lab", "-n", "keycloak"])
        self.assertEqual(err.getvalue().strip(),
                         "replica: kubectl get cluster keycloak-db -o json: connection refused")

    def test_main_reports_a_missing_kubectl(self):
        err = io.StringIO()
        with mock.patch.object(replica.subprocess, "run", side_effect=FileNotFoundError("kubectl")), \
                redirect_stderr(err):
            self.assertEqual(replica.main(["rebuild", "--replica", "keycloak-db-2"]), 1)
        self.assertTrue(err.getvalue().startswith("replica: kubectl get cluster keycloak-db -o json: "))

    def test_rebuild_needs_the_replica_named(self):
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            replica.main(["rebuild"])

    def test_a_streaming_answer_that_is_not_two_fields_counts_as_no_answer(self):
        for out in ("", "t", "t|x", "x|0", "t|0|1"):
            done = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
            self.assertIsNone(replica.streaming(lambda args, check=True: done, "keycloak-db-2"), out)


if __name__ == "__main__":
    unittest.main()
