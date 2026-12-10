"""The identity acceptance check's own logic, without a cluster: a healthy identity passes, and a
missing database instance, a replica that is not ready, two replicas that never joined one cache
cluster, or kubectl failing each make it fail."""
import contextlib
import importlib.util
import io
import json
import os
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "identity_acceptance", os.path.join(ROOT, "modules", "identity", "tests", "acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

PODS = ["keycloak-6c9d-aaaaa", "keycloak-6c9d-bbbbb"]


def view(count, members):
    return (f"2026-12-10 INFO [org.infinispan.CLUSTER] ISPN000094: Received new cluster view for "
            f"channel ISPN: [{members[0]}-1|{count}] ({count}) [{', '.join(m + '-1' for m in members)}]\n")


def pod(name, is_ready=True, deleting=False):
    meta = {"name": name}
    if deleting:
        meta["deletionTimestamp"] = "2026-12-10T00:00:00Z"
    return {"metadata": meta,
            "status": {"conditions": [{"type": "Ready", "status": "True" if is_ready else "False"}]}}


class Platform:
    """kubectl answers for one identity module; every field can be broken on its own."""

    def __init__(self):
        self.status = {"readyInstances": 2, "currentPrimary": "keycloak-db-1"}
        self.pods = [pod(n) for n in PODS]
        self.logs = {n: view(1, [n]) + view(2, PODS) for n in PODS}
        self.calls = []

    def run(self, args):
        self.calls.append(args)
        if args[2:4] == ["get", "clusters.postgresql.cnpg.io"]:
            return json.dumps({"status": self.status})
        if args[2:4] == ["get", "pods"]:
            return json.dumps({"items": self.pods})
        if args[2] == "logs":
            return self.logs[args[3]]
        raise AssertionError(args)


def failed(results):
    return [name for name, passed, _ in results if not passed]


class CheckTest(unittest.TestCase):
    def test_a_healthy_identity_passes(self):
        p = Platform()
        results = acceptance.check(p.run)
        self.assertEqual(failed(results), [])
        self.assertEqual(len(results), 4)

    def test_it_only_reads(self):
        p = Platform()
        acceptance.check(p.run)
        verbs = {args[2] for args in p.calls}
        self.assertEqual(verbs, {"get", "logs"})

    def test_one_database_instance_fails(self):
        p = Platform()
        p.status["readyInstances"] = 1
        self.assertEqual(failed(acceptance.check(p.run)), ["database instances ready"])

    def test_no_primary_fails(self):
        p = Platform()
        del p.status["currentPrimary"]
        self.assertEqual(failed(acceptance.check(p.run)), ["database instances ready"])

    def test_a_database_without_status_fails(self):
        p = Platform()
        p.status = {}
        self.assertIn("database instances ready", failed(acceptance.check(p.run)))

    def test_a_replica_not_ready_fails(self):
        p = Platform()
        p.pods[1] = pod(PODS[1], is_ready=False)
        # The ready one still sees it in its cache view, which is no longer the ready set.
        self.assertEqual(failed(acceptance.check(p.run)), ["keycloak replicas ready", f"{PODS[0]} cache view"])

    def test_a_terminating_replica_does_not_count(self):
        p = Platform()
        p.pods[1] = pod(PODS[1], deleting=True)
        self.assertEqual(failed(acceptance.check(p.run)), ["keycloak replicas ready", f"{PODS[0]} cache view"])

    def test_two_separate_servers_fail(self):
        # Both ready, but each only ever saw itself: no shared sessions or caches.
        p = Platform()
        p.logs = {n: view(1, [n]) for n in PODS}
        self.assertEqual(failed(acceptance.check(p.run)), [f"{n} cache view" for n in PODS])

    def test_two_member_views_with_a_departed_pod_fail(self):
        # During a replacement each ready pod may still see a pod that is gone: two members, but
        # not the two ready replicas.
        p = Platform()
        gone = "keycloak-6c9d-zzzzz"
        p.logs = {PODS[0]: view(2, [PODS[0], gone]), PODS[1]: view(2, [PODS[1], gone])}
        self.assertEqual(failed(acceptance.check(p.run)), [f"{n} cache view" for n in PODS])

    def test_a_member_whose_name_only_shares_a_prefix_is_not_the_pod(self):
        p = Platform()
        p.logs[PODS[0]] = view(2, [PODS[0], PODS[1] + "x"])
        self.assertEqual(failed(acceptance.check(p.run)), [f"{PODS[0]} cache view"])

    def test_the_latest_view_counts(self):
        # Joined, then the other replica left: the current view has one member.
        p = Platform()
        p.logs[PODS[0]] = view(2, PODS) + view(1, PODS[:1])
        self.assertEqual(failed(acceptance.check(p.run)), [f"{PODS[0]} cache view"])

    def test_a_log_without_a_view_fails(self):
        p = Platform()
        p.logs[PODS[0]] = "nothing about caches\n"
        self.assertEqual(failed(acceptance.check(p.run)), [f"{PODS[0]} cache view"])


class MainTest(unittest.TestCase):
    def run_main(self, platform):
        out = io.StringIO()
        with mock.patch.object(acceptance, "kubectl", lambda context: platform.run), \
                contextlib.redirect_stdout(out):
            code = acceptance.main([])
        return code, out.getvalue()

    def test_exit_zero_when_healthy(self):
        code, out = self.run_main(Platform())
        self.assertEqual(code, 0)
        self.assertNotIn("FAIL", out)

    def test_exit_one_when_a_check_fails(self):
        p = Platform()
        p.status["readyInstances"] = 0
        code, out = self.run_main(p)
        self.assertEqual(code, 1)
        self.assertIn("FAIL database instances ready", out)

    def test_exit_one_when_kubectl_fails(self):
        class Down:
            def run(self, args):
                raise acceptance.Failed("kubectl get: connection refused")
        code, out = self.run_main(Down())
        self.assertEqual(code, 1)
        self.assertIn("FAIL kubectl get: connection refused", out)

    def test_exit_one_when_kubectl_answers_garbage(self):
        class Garbage:
            def run(self, args):
                return "not json"
        code, out = self.run_main(Garbage())
        self.assertEqual(code, 1)

    def test_no_checks_at_all_is_a_failure(self):
        out = io.StringIO()
        with mock.patch.object(acceptance, "check", lambda run, namespace: []), \
                contextlib.redirect_stdout(out):
            self.assertEqual(acceptance.main([]), 1)

    def test_kubectl_missing_is_a_failure_not_a_crash(self):
        with mock.patch.object(acceptance.subprocess, "run", side_effect=FileNotFoundError("kubectl")):
            with self.assertRaises(acceptance.Failed):
                acceptance.kubectl(None)(["get", "pods"])


if __name__ == "__main__":
    unittest.main()
