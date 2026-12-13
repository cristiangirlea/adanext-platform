"""The alerts module's acceptance check against a fake Alertmanager: it passes when the Watchdog is
active and the test alert's request to its own receiver succeeds, whatever other receivers do, and
names each problem: no Watchdog, an earlier run's alert in flight, another run started at the same
time, a failed request, no request at all, a test alert that did not arrive, is silenced or is not processed, a wait that is too short,
and an Alertmanager it cannot read."""
import contextlib
import datetime
import http.server
import importlib.util
import io
import json
import os
import threading
import unittest
import unittest.mock
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location("alerts_check", os.path.join(ROOT, "modules", "alerts", "tests", "acceptance.py"))
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)


class Alertmanager:
    """A fake: it holds alerts, and on each new alert counts a request to receiver `acceptance`
    that succeeds, fails (`fail`) or never happens (`silent`), while the watchdog's requests fail
    and other alerts' succeed, which must not count. A new alert is "unprocessed" until the check's
    wait ends (`process`), then active or `suppressed` (or stays unprocessed: `stuck`)."""

    def __init__(self, watchdog=True, fail=False, silent=False, drop=False, status=200, metrics=True,
                 suppressed=False, stuck=False, earlier=False, concurrent=False):
        am = self
        self.alerts = [{"labels": {"alertname": "Watchdog", "severity": "none"}, "status": {"state": "active"}}] if watchdog else []
        if earlier:
            self.alerts.append({"labels": {"alertname": "AlertPathTest", "run": "0"}, "status": {"state": "active"},
                                "endsAt": "2026-01-01T00:03:00Z"})
        self.final = "unprocessed" if stuck else "suppressed" if suppressed else "active"
        self.sent, self.failed, self.others = 3.0, 1.0, 0
        self.posted = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, code, body, kind="application/json"):
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                if status != 200:
                    return self.reply(status, "unavailable", "text/plain")
                if url.path == "/metrics":
                    am.others += 1
                    lines = ['alertmanager_notification_requests_failed_total{integration="email",receiver_name="acceptance"} 7',
                             f'alertmanager_notification_requests_total{{integration="webhook",receiver_name="platform"}} {am.others}',
                             f'alertmanager_notification_requests_failed_total{{integration="webhook",receiver_name="watchdog"}} {am.others}']
                    if metrics:
                        lines += [f'alertmanager_notification_requests_total{{integration="webhook",receiver_name="acceptance"}} {am.sent}',
                                  f'alertmanager_notification_requests_failed_total{{integration="webhook",receiver_name="acceptance"}} {am.failed}']
                    return self.reply(200, "\n".join(lines) + "\n", "text/plain")
                if url.path == "/api/v2/alerts":
                    want = urllib.parse.parse_qs(url.query)["filter"][0].split('"')[1]
                    found = [a for a in am.alerts if a["labels"]["alertname"] == want]
                    return self.reply(200, json.dumps(found))
                self.reply(404, "not found", "text/plain")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                am.posted += body
                if not drop:
                    am.alerts += [dict(a, status={"state": "unprocessed"}) for a in body]
                if concurrent:
                    # Another run that saw no test alert either posts its own now.
                    am.alerts.append({"labels": {"alertname": "AlertPathTest", "run": "1"},
                                      "status": {"state": "active"}, "endsAt": "2026-01-01T00:04:00Z"})
                if fail:
                    am.failed += 1
                elif not silent:
                    am.sent += 1
                self.reply(200, "")

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def process(self, seconds):
        for a in self.alerts:
            if a["status"]["state"] == "unprocessed":
                a["status"]["state"] = self.final

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class CheckTest(unittest.TestCase):
    def run_against(self, wait="60", **kwargs):
        am = Alertmanager(**kwargs)
        self.addCleanup(am.close)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(check.time, "sleep", side_effect=am.process) as sleep:
            code = check.main(["--alertmanager", am.url, "--wait", wait])
        return code, out.getvalue() + err.getvalue(), am, sleep

    def test_a_working_path_passes_and_waits_for_the_group(self):
        code, text, am, sleep = self.run_against()
        self.assertEqual(code, 0, text)
        self.assertIn("PASS", text)
        sleep.assert_called_once_with(60)
        # The receiver's own counts only: the watchdog's failures and other alerts' requests changed too.
        self.assertGreater(am.others, 1)

    def test_the_test_alert_is_a_group_of_its_own_and_ends(self):
        before = datetime.datetime.now(datetime.timezone.utc)
        code, text, am, _ = self.run_against()
        self.assertEqual(len(am.posted), 1)
        alert = am.posted[0]
        labels = alert["labels"]
        self.assertEqual(labels["alertname"], "AlertPathTest")
        self.assertEqual(labels["severity"], "none")
        self.assertEqual(labels["job"], f"alerts-acceptance-{labels['run']}")
        ends = datetime.datetime.fromisoformat(alert["endsAt"].replace("Z", "+00:00"))
        # Active for 4 minutes whatever the wait: past the longest wait (2 minutes) and the route's
        # 1-minute retries, so an overlapping run, however long it waits, still sees this alert.
        self.assertTrue(before + datetime.timedelta(seconds=240) <= ends < before + datetime.timedelta(seconds=250))
        code, text, am3, _ = self.run_against(wait="15")
        ends3 = datetime.datetime.fromisoformat(am3.posted[0]["endsAt"].replace("Z", "+00:00"))
        self.assertLess(abs((ends3 - ends).total_seconds()), 10)
        # A second run makes a new group, not a member of the first one's.
        code, text, am2, _ = self.run_against()
        self.assertNotEqual(am2.posted[0]["labels"]["job"], labels["job"])

    def test_no_watchdog_fails(self):
        code, text, *_ = self.run_against(watchdog=False)
        self.assertEqual(code, 1)
        self.assertIn("no active Watchdog alert", text)

    def test_a_failed_request_fails(self):
        code, text, *_ = self.run_against(fail=True)
        self.assertEqual(code, 1)
        self.assertIn("1 request(s) to your receiver failed", text)

    def test_no_request_fails(self):
        code, text, *_ = self.run_against(silent=True)
        self.assertEqual(code, 1)
        self.assertIn("no request sent to your receiver within 60s", text)

    def test_a_test_alert_that_did_not_arrive_fails(self):
        code, text, *_ = self.run_against(drop=True)
        self.assertEqual(code, 1)
        self.assertIn("the test alert is not in Alertmanager after sending it", text)

    def test_a_silenced_test_alert_fails_though_its_state_is_known_only_later(self):
        code, text, *_ = self.run_against(suppressed=True)
        self.assertEqual(code, 1)
        self.assertIn("the test alert is silenced or inhibited", text)
        self.assertNotIn("no request sent", text)
        code, text, *_ = self.run_against(stuck=True)
        self.assertEqual(code, 1)
        self.assertIn("the test alert is 'unprocessed' after 60s, not active", text)

    def test_an_earlier_runs_alert_in_flight_stops_the_check_before_it_sends(self):
        code, text, am, sleep = self.run_against(earlier=True)
        self.assertEqual(code, 1)
        self.assertIn("an earlier run's test alert is in flight until 2026-01-01T00:03:00Z", text)
        self.assertEqual(am.posted, [])
        sleep.assert_not_called()

    def test_another_run_started_at_the_same_time_fails_both(self):
        code, text, am, sleep = self.run_against(concurrent=True)
        self.assertEqual(code, 1)
        self.assertIn("another run's test alert arrived during this run, so the counts may be its: "
                      "run the check again after 2026-01-01T00:04:00Z", text)
        self.assertNotIn("PASS", text)

    def test_a_wait_out_of_range_is_refused(self):
        for wait in ("10", "121"):
            code, text, am, sleep = self.run_against(wait=wait)
            self.assertEqual(code, 1)
            self.assertIn("--wait must be from 15 to 120 seconds", text)
            self.assertEqual(am.posted, [])

    def test_an_unreadable_alertmanager_is_named(self):
        code, text, *_ = self.run_against(status=503)
        self.assertEqual(code, 1)
        self.assertRegex(text, r"/api/v2/alerts\?filter=\S+: cannot read it \(HTTPError\)")
        code, text, *_ = self.run_against(metrics=False)
        self.assertEqual(code, 1)
        self.assertIn("/metrics: no alertmanager_notification_requests_total for receiver acceptance", text)
        with unittest.mock.patch.object(check.urllib.request, "urlopen",
                                        side_effect=check.http.client.IncompleteRead(b"[")):
            with self.assertRaisesRegex(check.Failed, r"cannot read it \(IncompleteRead\)"):
                check.check("http://127.0.0.1:9", 15, sleep=lambda s: None)


if __name__ == "__main__":
    unittest.main()
