"""The gateway's limits: the policy the gateway module renders, the values it reads, and the
telemetry and dashboard that show the calls it refuses."""
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402
from alerts_test import ROOT, rules  # noqa: E402
from platformctl import common, settings, values  # noqa: E402

GATEWAY = os.path.join(ROOT, "modules", "gateway", "profiles", "local")
EXAMPLE = os.path.join(ROOT, "config", "platform.example.toml")
DASHBOARD = os.path.join(ROOT, "modules", "dashboards", "base", "dashboards", "gateway.json")


def kustomize(path):
    r = subprocess.run(["kubectl", "kustomize", path], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise AssertionError(f"kubectl kustomize {path}: {r.stderr}")
    return r.stdout


def limits_policy(docs):
    found = [d for d in docs if d.get("kind") == "AgentgatewayPolicy" and d["metadata"]["name"] == "mcp-limits"]
    assert len(found) == 1, found
    return found[0]


class LimitsPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = kustomize(GATEWAY)
        cls.example = common.load_toml(EXAMPLE)
        settings.check(cls.example, os.path.join(ROOT, "modules"))

    def test_the_policy_limits_each_user_then_each_company_on_the_whole_gateway(self):
        policy = limits_policy(rendered.documents(self.text))
        self.assertEqual(policy["metadata"]["namespace"], "agentgateway-system")
        self.assertEqual(policy["spec"]["targetRefs"], [{"group": "gateway.networking.k8s.io", "kind": "Gateway",
                                                         "name": "agentgateway-proxy"}])
        local = policy["spec"]["traffic"]["rateLimit"]["local"]
        # The user's limit first: a call refused by a later limit is given back to the earlier ones.
        self.assertEqual([r["key"] for r in local], ["jwt.sub", "jwt.company"])
        self.assertEqual([r["unit"] for r in local], ["Seconds", "Seconds"])
        self.assertEqual(policy["spec"]["frontend"], {"http": {"maxBufferSize": "${PLATFORM_LIMITS_MESSAGE_BYTES}"}})

    def test_the_settings_reach_the_policy_as_whole_numbers(self):
        policy = limits_policy(rendered.documents(values.substitute(self.text, self.example)))
        limits = self.example["limits"]
        user, company = policy["spec"]["traffic"]["rateLimit"]["local"]
        self.assertEqual((user["requests"], user["burst"]),
                         (limits["user_requests_per_second"], limits["user_burst"]))
        self.assertEqual((company["requests"], company["burst"]),
                         (limits["company_requests_per_second"], limits["company_burst"]))
        self.assertEqual(policy["spec"]["frontend"]["http"]["maxBufferSize"], limits["message_bytes"])
        for value in (user["requests"], user["burst"], company["requests"], company["burst"]):
            self.assertIs(type(value), int)

    def test_no_other_policy_sets_a_rate_limit_or_the_request_size(self):
        for module in sorted(os.listdir(os.path.join(ROOT, "modules"))):
            profile = os.path.join(ROOT, "modules", module, "profiles", "local")
            if not os.path.isdir(profile):
                continue
            for doc in rendered.documents(kustomize(profile)):
                if doc.get("kind") != "AgentgatewayPolicy" or doc["metadata"]["name"] == "mcp-limits":
                    continue
                with self.subTest(module=module, policy=doc["metadata"]["name"]):
                    self.assertNotIn("rateLimit", doc["spec"].get("traffic", {}))
                    self.assertNotIn("http", doc["spec"].get("frontend", {}))


class RefusalsTest(unittest.TestCase):
    def test_refusals_are_counted_by_reason_per_company(self):
        group = [r for _, g, r in rules() if g == "gateway-limits"]
        self.assertEqual([r.get("record") or r["alert"] for r in group],
                         ["gateway:company_limited:ratio_rate30m", "GatewayCompanyLimited"])
        for rule in group:
            with self.subTest(rule=rule.get("record") or rule["alert"]):
                # A refused call is answered 200 on an MCP route: only its reason tells.
                self.assertIn('reason="RateLimit"', rule["expr"])
                self.assertNotIn("status", rule["expr"])
                self.assertNotIn("sum(", rule["expr"].replace(" ", ""))
        self.assertIn("{{ $labels.company }}", group[1]["annotations"]["description"])

    def test_the_objectives_leave_refused_calls_out(self):
        import re
        selectors = [s for _, g, r in rules() if g in ("gateway-slo", "gateway-slo-window")
                     for s in re.findall(r"agentgateway_\w+\{([^}]*)\}", r["expr"])]
        self.assertGreater(len(selectors), 20)
        for selector in selectors:
            with self.subTest(selector=selector):
                self.assertIn('reason!="RateLimit"', selector)

    def test_the_refused_share_leaves_refused_tokens_out_and_is_0_without_refusals(self):
        record = [r for _, g, r in rules() if r.get("record") == "gateway:company_limited:ratio_rate30m"][0]
        total = 'sum by (company) (rate(agentgateway_requests_total{job="gateway",reason!="JwtAuth"}[30m]))'
        self.assertTrue(record["expr"].endswith(f" or {total} * 0) / {total}"), record["expr"])

    def test_the_dashboard_shows_refusals_by_reason(self):
        with open(DASHBOARD, encoding="utf-8") as f:
            panels = {p["title"]: p for p in json.load(f)["panels"]}
        expr = panels["Calls refused by rate limits, by company"]["targets"][0]["expr"]
        self.assertIn('reason="RateLimit"', expr)
        self.assertIn('company=~"$company"', expr)
        self.assertIn("sum by (company)", expr)


if __name__ == "__main__":
    unittest.main()
