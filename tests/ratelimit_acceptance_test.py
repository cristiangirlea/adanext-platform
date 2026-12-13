"""The ratelimit module's acceptance check, run against a fake service on loopback."""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "ratelimit_acceptance", os.path.join(ROOT, "modules", "ratelimit", "tests", "acceptance.py"))
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)

METRICS = ('# HELP x\nratelimit_redis_cmd_time_seconds_count{pool="redis_pool"} 12\n'
           'ratelimit_service_response_time_seconds_count{grpc_method="ShouldRateLimit"} 6\n')
LIMITS = {"user": 350, "company": 6500}


class FakeService:
    """The service's HTTP endpoints, with what each answers set per test."""

    def __init__(self):
        self.health = (200, "OK")
        self.limits = dict(LIMITS)
        self.metrics = (200, METRICS)
        self.asked = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, text):
                body = text.encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/healthcheck":
                    self.reply(*fake.health)
                elif self.path == "/metrics":
                    self.reply(*fake.metrics)
                else:
                    self.reply(404, "")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.asked.append(body)
                (entry,) = body["descriptors"][0]["entries"]
                limit = fake.limits.get(entry["key"])
                status = {"code": "OK"}
                if limit is not None:
                    status["currentLimit"] = {"requestsPerUnit": limit, "unit": "MINUTE"}
                self.reply(200, json.dumps({"overallCode": "OK", "statuses": [status]}))

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeService()
        self.addCleanup(self.fake.close)

    def run_check(self):
        lines = []
        results = acceptance.check(self.fake.url, self.fake.url, LIMITS, out=lines.append)
        return results, "\n".join(lines)

    def test_a_healthy_service_with_the_settings_limits_passes(self):
        results, out = self.run_check()
        self.assertEqual(results, [True, True, True, True], out)
        # It asks under a key nobody has, so it spends no user's or company's allowance.
        self.assertEqual([b["descriptors"][0]["entries"][0]["value"] for b in self.fake.asked],
                         ["_acceptance", "_acceptance"])
        self.assertEqual({b["domain"] for b in self.fake.asked}, {"mcp"})

    def test_a_service_without_its_store_fails_the_health_check(self):
        self.fake.health = (500, "")
        self.assertEqual(self.run_check()[0][0], False)

    def test_a_limit_other_than_the_settings_fails(self):
        self.fake.limits["company"] = 6000
        results, out = self.run_check()
        self.assertEqual(results[1:3], [True, False], out)
        self.assertIn("6000", out)

    def test_a_key_the_service_does_not_limit_fails(self):
        del self.fake.limits["user"]
        results, out = self.run_check()
        self.assertEqual(results[1], False)
        self.assertIn("no limit for user", out)

    def test_a_service_the_gateway_never_asked_fails(self):
        self.fake.metrics = (200, '# HELP x\nratelimit_redis_cmd_time_seconds_count{pool="redis_pool"} 2\n')
        self.assertEqual(self.run_check()[0][3], False)

    def test_answers_that_are_not_readable_fail_without_a_traceback(self):
        for body in ('{"statuses": ["OK"]}', '{"statuses": []}', "[]", "not json"):
            with self.subTest(body=body):
                with mock.patch.object(acceptance, "read", return_value=(200, body)):
                    self.assertEqual(acceptance.loaded_limit("http://x", "user"), (None, f"unreadable answer: {body}"))
        for value in ("abc", "NaN", "-1", "+Inf", "1e308\nratelimit_service_response_time_seconds_count{grpc_method=\"ShouldRateLimit\"} 1e308"):
            with self.subTest(value=value):
                self.fake.metrics = (200, f'ratelimit_service_response_time_seconds_count{{grpc_method="ShouldRateLimit"}} {value}\n')
                results, out = self.run_check()
                self.assertEqual(results[3], False, out)

    def test_unreadable_metrics_fail(self):
        self.fake.metrics = (503, "")
        results, out = self.run_check()
        self.assertEqual(results[3], False)
        self.assertIn("metrics: 503", out)

    def test_no_service_at_all_fails_every_check_without_a_traceback(self):
        url = self.fake.url
        self.fake.close()
        lines = []
        results = acceptance.check(url, url, LIMITS, out=lines.append)
        self.assertEqual(results, [False, False, False, False])
        self.assertIn("no answer", "\n".join(lines))


class LimitsFromTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        os.makedirs(os.path.join(self.dir.name, "config"))
        patcher = mock.patch.object(acceptance, "ROOT", self.dir.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def settings(self, text):
        with open(os.path.join(self.dir.name, "config", "platform.local.toml"), "w", encoding="utf-8") as f:
            f.write(text)

    def args(self, user=None, company=None):
        return mock.Mock(user_per_minute=user, company_per_minute=company)

    def test_the_settings_give_a_minute_of_calls_and_a_burst(self):
        self.settings("[limits]\nuser_requests_per_second = 5\nuser_burst = 50\n"
                      "company_requests_per_second = 100\ncompany_burst = 500\n")
        self.assertEqual(acceptance.limits_from(self.args()), {"user": 350, "company": 6500})

    def test_a_flag_wins_over_the_settings(self):
        self.settings("[limits]\nuser_requests_per_second = 5\nuser_burst = 50\n"
                      "company_requests_per_second = 100\ncompany_burst = 500\n")
        self.assertEqual(acceptance.limits_from(self.args(user=7)), {"user": 7, "company": 6500})

    def test_a_missing_or_wrong_value_stops_with_its_flag(self):
        for text in ("", "limits = 3\n", "[limits]\nuser_requests_per_second = true\nuser_burst = 1\n"):
            with self.subTest(text=text):
                self.settings(text)
                with self.assertRaises(SystemExit) as e:
                    acceptance.limits_from(self.args())
                self.assertIn("--user-per-minute", str(e.exception))

    def test_main_reads_its_flags_and_reports(self):
        fake = FakeService()
        self.addCleanup(fake.close)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = acceptance.main(["--url", fake.url, "--metrics", fake.url,
                                    "--user-per-minute", "350", "--company-per-minute", "6500"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("4/4 passed", out.getvalue())


if __name__ == "__main__":
    unittest.main()
