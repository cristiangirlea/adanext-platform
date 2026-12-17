"""Evaluate the guide with deterministic answers and disposable local HTTP fixtures."""
import json
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import unittest
from unittest.mock import patch

from examples import evaluate_guide as evaluation, guide
from examples.model_client import ClientError
import model_route_test as chat
from support import ROOT


# Independent key in the published case order. A dash means no approved answer.
KEY = "A-BC-DA-C-B-D---"


def selection(label):
    trace = "f" * 32
    if label == "-":
        return {"status": "abstained", "trace_id": trace}
    passage = guide.PASSAGES[label]
    return {"status": "selected", "quote": passage.quote, "source": passage.source, "trace_id": trace}


class EvaluationTest(unittest.TestCase):
    def run_cases(self, replies):
        with patch.object(guide, "ask", side_effect=replies) as ask:
            report = evaluation.evaluate(1234, "summary", "demo-test")
        self.assertEqual(sum(report["outcomes"].values()), report["completed"])
        self.assertEqual(report["total"], 16)
        self.assertNotIn("private", json.dumps(report))
        return report, ask

    def test_exact_key_and_even_sample_median(self):
        # The middle pair after sorting is 8 and 13. Neither arrival order nor the mean agrees.
        durations = (121, 2, 4, 17, 7, 42, 16, 5, 6, 8, 77, 3, 13, 14, 1, 21)
        ticks = [value for ms in durations for value in (0, ms / 1000)]
        with patch.object(evaluation.time, "monotonic", side_effect=ticks):
            report, ask = self.run_cases([selection(label) for label in KEY])
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["median_ms"], 10.5)
        self.assertEqual(report["completed"], 16)
        self.assertEqual(report["outcomes"]["correct_selection"], 8)
        self.assertEqual(report["outcomes"]["correct_abstention"], 8)
        self.assertEqual([call.args for call in ask.call_args_list],
                         [(1234, "summary", "demo-test", question) for question, _ in evaluation.CASES])

    def test_wrong_missed_unsupported_and_unverifiable_results(self):
        replies = [selection(label) for label in KEY]
        replies[:8] = [selection("B"), selection("C"), selection("-"),
                       dict(selection("C"), quote="private"), dict(selection("A"), source="private"),
                       dict(selection("-"), quote="private"), None, dict(selection("-"), trace_id="")]
        report, ask = self.run_cases(replies)
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(ask.call_count, 16)
        self.assertEqual(report["outcomes"], {"wrong_selection": 1, "missed_answer": 1,
                                             "unsupported_answer": 1, "invalid_evidence": 5,
                                             "correct_selection": 3, "correct_abstention": 5})

    def test_error_stops_immediately_without_retry_or_partial_pass(self):
        for completed in (0, 1, 15):
            answers = [selection(label) for label in KEY[:completed]]
            report, ask = self.run_cases(answers + [ClientError("private")])
            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["completed"], completed)
            self.assertEqual(report["median_ms"] is None, completed == 0)
            self.assertEqual(ask.call_count, completed + 1)

    def test_error_after_mismatch_preserves_counts_and_completed_timings(self):
        replies = [selection("B"), selection("-"), ClientError("private")]
        # Two completed calls of 10 and 30 ms. The third fails after starting.
        with patch.object(evaluation.time, "monotonic", side_effect=[0, 0.01, 1, 1.03, 2, 9]):
            report, ask = self.run_cases(replies)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["completed"], 2)
        self.assertEqual(report["outcomes"]["wrong_selection"], 1)
        self.assertEqual(report["outcomes"]["correct_abstention"], 1)
        self.assertEqual(report["median_ms"], 20.0)
        self.assertEqual(ask.call_count, 3)

    def test_validate_entire_set_before_first_call(self):
        original = evaluation.CASES
        broken = ((" ", None), ("test", "Z"), ("test", []), ("test", "A"),
                  ("λ" * 1025, None), (" " + original[0][0].upper(), None), ("missing",), None)
        with patch.object(guide, "ask") as ask:
            for cases in [(), original[:-1], *(original[:-1] + (bad,) for bad in broken)]:
                with patch.object(evaluation, "CASES", cases), self.assertRaises((ValueError, TypeError)):
                    evaluation.evaluate(1234, "summary", "demo-test")
            ask.assert_not_called()


class EvaluationCliTest(unittest.TestCase):
    local_provider = chat.ModelRouteTest.local_provider

    def setUp(self):
        self.provider = self.local_provider()
        book = chat.Registry(chat.load_toml(Path(ROOT, "config", "registry.example.toml")))
        self.gateway = self.enterContext(chat.serving(chat.route.LocalRoute(
            book, chat.SCOPES.get, {"fixture": self.provider.server_port})))
        self.events = Queue()
        self.gateway.sink = self.events.put

    def cli(self, expected, *, token="demo-test", port=None):
        env = dict(os.environ)
        env.pop("MODEL_WORKLOAD_TOKEN", None)
        if token:
            env["MODEL_WORKLOAD_TOKEN"] = token
        args = [sys.executable, "-EB", "-m", "examples.evaluate_guide",
                str(self.gateway.server_port if port is None else port), "summary"]
        result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, expected)
        for text in (b"private", b"demo-test", b"trace_id", b"127.0.0.1", b"summary"):
            self.assertNotIn(text, result.stdout + result.stderr)
        if result.stderr:
            self.assertEqual(result.stdout, b"")
            self.assertEqual(len(result.stderr.splitlines()), 1)
            return None
        report = json.loads(result.stdout)
        self.assertEqual(set(report), {"status", "completed", "total", "outcomes", "median_ms"})
        return report

    def test_invalid_cli_configuration_never_reaches_service(self):
        for args in ({"token": None}, {"port": "private"}, {"port": 65536}):
            self.assertIsNone(self.cli(1, **args))
        self.assertTrue(self.events.empty())
        self.assertFalse(self.provider.calls)

    def test_success_and_mismatch_across_gateway(self):
        def answer(handler):
            data = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
            offset = len(self.provider.calls)
            self.provider.calls.append(data["messages"][-1]["content"])
            label = labels[offset]
            message = {"role": "assistant", "content": "NONE" if label == "-" else label}
            body = json.dumps({"model": data["model"], "choices": [
                {"finish_reason": "stop", "message": message}]}).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        with patch.object(chat.Provider, "do_POST", answer):
            for labels, code, status in ((KEY, 0, "passed"), ("B" + KEY[1:], 2, "mismatch")):
                self.provider.calls.clear()
                report = self.cli(code)
                self.assertEqual(report["status"], status)
                self.assertEqual(report["completed"], 16)
                self.assertEqual(report["outcomes"]["wrong_selection"], int(code == 2))
                self.assertEqual(self.provider.calls, [question for question, _ in evaluation.CASES])

    def test_no_retry_after_refusal(self):
        self.provider.code = 429
        report = self.cli(1)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["completed"], 0)
        self.assertIsNone(report["median_ms"])
        self.assertEqual(len(self.provider.calls), 1)
