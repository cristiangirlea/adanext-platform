"""The gateway's per-backend health: the rules and the dashboard count the same requests as a
backend's failures, and every alert names the backend it is about."""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from alerts_test import ROOT, rules  # noqa: E402

# The reasons the pinned gateway gives a failure of the backend it chose: a server error it
# answered (Upstream, or MCP for an MCP server), a refused connection (UpstreamFailure), a timeout
# (all measured), and no healthy or resolvable endpoint (NoHealthyBackend, from the source). Other
# 5xx reasons are the gateway's own.
BACKEND_FAILURE = 'status=~"5..", reason=~"Upstream|UpstreamFailure|Timeout|NoHealthyBackend|MCP"'
GATEWAY = os.path.join(ROOT, "modules", "dashboards", "base", "dashboards", "gateway.json")


def squeeze(selector):
    return re.sub(r"\s+", "", selector)


def backend_rules():
    return [r for _, g, r in rules() if g == "gateway-backends"]


class BackendRulesTest(unittest.TestCase):
    def test_a_backend_s_failures_are_the_measured_reasons_with_a_server_error(self):
        errors = [r for r in backend_rules() if r.get("record", "").startswith("gateway:backend_errors:")]
        self.assertEqual(len(errors), 2)
        for rule in errors:
            with self.subTest(record=rule["record"]):
                self.assertIn(squeeze(BACKEND_FAILURE), squeeze(rule["expr"]))
                # No failure at all is a ratio of 0, not a missing one.
                self.assertIn(" or gateway:backend_requests:rate", rule["expr"])

    def test_requests_no_backend_handled_are_left_out(self):
        for rule in backend_rules():
            for selector in re.findall(r"agentgateway_\w+\{([^}]*)\}", rule["expr"]):
                with self.subTest(rule=rule.get("alert") or rule["record"], selector=selector):
                    self.assertIn('backend!="unknown"', selector)
                    self.assertIn('job="gateway"', selector)

    def test_each_alert_is_per_backend_and_names_it(self):
        alerts = [r for r in backend_rules() if "alert" in r]
        self.assertEqual(sorted(r["alert"] for r in alerts),
                         ["GatewayBackendDown", "GatewayBackendErrors", "GatewayBackendSlow"])
        recorded = {r["record"]: r["expr"] for r in backend_rules() if "record" in r}
        for rule in alerts:
            with self.subTest(alert=rule["alert"]):
                self.assertIn("{{ $labels.backend }}", rule["annotations"]["description"])
                for name in re.findall(r"gateway:backend_\w+:\w+", rule["expr"]):
                    self.assertIn("sum by (backend)", recorded[name])
                for agg in re.findall(r"\b(sum|max|min|avg|count)\b(?! by \(backend\))", rule["expr"]):
                    self.fail(f"{rule['alert']}: {agg} without by (backend): {rule['expr']}")

    def test_the_slow_share_uses_the_settings_threshold_and_leaves_streams_and_client_errors_out(self):
        slow = [r for r in backend_rules() if r.get("record") == "gateway:backend_slow:ratio_rate30m"][0]
        self.assertEqual(re.findall(r'le="([^"]+)"', slow["expr"]), ["2.5", "+Inf"])
        self.assertEqual(slow["expr"].count('method!="GET",status!~"4.."'), 2)
        alert = [r for r in backend_rules() if r.get("alert") == "GatewayBackendSlow"][0]
        self.assertIn('method!="GET",status!~"4.."', alert["expr"])


class BackendPanelsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(GATEWAY, encoding="utf-8") as f:
            cls.panels = {p["title"]: p for p in json.load(f)["panels"]}

    def expr(self, title):
        return self.panels[title]["targets"][0]["expr"]

    def test_the_panels_count_failures_as_the_rules_do(self):
        expr = self.expr("Backend failures, by backend")
        self.assertIn(squeeze(BACKEND_FAILURE), squeeze(expr))

    def test_promtool_evaluates_the_failure_panel_s_own_query(self):
        """The rule tests run this panel's query (all companies, 5 minutes) and expect a line for
        every backend, 0 for one that never failed; this keeps that copy the panel's."""
        expr = self.expr("Backend failures, by backend")
        self.assertRegex(expr, r"^\(sum by \(backend\) .+ or sum by \(backend\) .+ \* 0\) / sum by \(backend\) ")
        copy = expr.replace("$company", ".*").replace("$__rate_interval", "5m").replace("'", "''")
        with open(os.path.join(ROOT, "modules", "telemetry", "tests", "rules-test.yml"), encoding="utf-8") as f:
            self.assertIn(f"      - expr: '{copy}'\n", f.read())

    def test_each_panel_is_per_backend_for_the_chosen_companies(self):
        for title in ("Calls per second, by backend", "Backend failures, by backend",
                      "Call duration, 95th percentile, by backend"):
            with self.subTest(panel=title):
                expr = self.expr(title)
                self.assertRegex(expr, r"sum by \(backend(, le)?\)")
                for selector in re.findall(r"agentgateway_\w+\{([^}]*)\}", expr):
                    self.assertIn('company=~"$company"', selector)
                    self.assertIn('backend!="unknown"', selector)
        self.assertIn('method!="GET", status!~"4.."', self.expr("Call duration, 95th percentile, by backend"))

    def test_the_warning_steps_aside_only_while_the_down_alert_fires(self):
        errors = [r for r in backend_rules() if r.get("alert") == "GatewayBackendErrors"][0]
        self.assertTrue(errors["expr"].endswith(
            ' unless on (backend) ALERTS{alertname="GatewayBackendDown",alertstate="firing"}'), errors["expr"])
        names = [r.get("alert") for r in backend_rules()]
        # Rules in a group run in order, so the down alert's state is current when the warning reads it.
        self.assertLess(names.index("GatewayBackendDown"), names.index("GatewayBackendErrors"))


if __name__ == "__main__":
    unittest.main()
