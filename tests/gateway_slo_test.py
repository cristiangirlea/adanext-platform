"""The gateway's objectives: their windows fit the metrics store's retention, and each burn-rate
alert's factor spends the share of the 14-day budget its description names."""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from alerts_test import EXAMPLE, ROOT, one, render, rules  # noqa: E402

sys.path.insert(0, ROOT)
from platformctl import settings, values  # noqa: E402

UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400, "y": 365 * 86400}
# How far back the store looks for a series' latest sample in a query without a range.
LOOKBACK = 300
WINDOW = 14 * 86400
DASHBOARDS = os.path.join(ROOT, "modules", "dashboards", "base", "dashboards")
# The share of the budget each burn spends over its long window, as its description says.
SPENDS = {"BurningFast": ("at least 2% of the 14-day error budget in an hour", 0.02),
          "Burning": ("at least 5% of the 14-day error budget in six hours", 0.05)}


def seconds(text):
    """A PromQL duration (1h30m, 2w1d, 90s) in seconds."""
    parts = re.findall(r"(\d+)(ms|[smhdwy])", text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise ValueError(f"not a duration: {text}")
    return sum(int(n) * UNITS[u] for n, u in parts)


# Grafana's ranges that follow the panel's step and the scrape interval: minutes, never days.
GRAFANA_STEP = {"$__rate_interval", "$__interval"}


def ranges(expr):
    """Every range a PromQL expression reads, in seconds: a range selector's, or a subquery's.
    Grafana's step-sized ranges are left out; any other variable is an error."""
    found = [r.split(":")[0] for r in re.findall(r"\[([^\]]+)\]", expr)]
    return [seconds(r) for r in found if r not in GRAFANA_STEP]


def lookback(expr):
    """How far back an expression reaches, in seconds: a subquery's range plus the longest range
    inside it, since its first step reads that far before its own start."""
    worst = 0
    for m in re.finditer(r"\[([^\]]+)\]", expr):
        found = m.group(1).split(":")[0].strip()
        outer = 0 if found in GRAFANA_STEP else seconds(found)
        inner = 0
        end = m.start()
        while end > 0 and expr[end - 1].isspace():
            end -= 1
        if ":" in m.group(1) and end > 0 and expr[end - 1] == ")":
            depth, i = 0, end - 1
            while i >= 0:
                depth += {")": 1, "(": -1}.get(expr[i], 0)
                if depth == 0:
                    break
                i -= 1
            inner = lookback(expr[i:end])
        worst = max(worst, outer + inner)
    return worst


def groups():
    with open(os.path.join(ROOT, "modules", "telemetry", "base", "rules.json"), encoding="utf-8") as f:
        return json.load(f)["groups"]


def dashboard_exprs():
    for name in sorted(os.listdir(DASHBOARDS)):
        with open(os.path.join(DASHBOARDS, name), encoding="utf-8") as f:
            dash = json.load(f)
        for panel in dash["panels"]:
            for target in panel.get("targets", []):
                yield name, target["expr"]


def slo_alerts():
    return [r for _, g, r in rules() if g == "gateway-slo" and "alert" in r]


class WindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sts = one(render("metrics"), "StatefulSet", "prometheus")
        cls.retention = seconds(re.search(r"--storage\.tsdb\.retention\.time=(\S+)\n", sts).group(1))

    def test_the_objectives_window_fits_the_store_s_retention_with_a_day_to_spare(self):
        self.assertEqual(self.retention, 15 * 86400)
        self.assertLessEqual(WINDOW + 86400, self.retention)
        recorded = {r["record"]: ranges(r["expr"]) for _, _, r in rules() if "record" in r}
        self.assertEqual(recorded["gateway:slo_availability_errors:ratio_rate14d"], [WINDOW, WINDOW])
        self.assertEqual(recorded["gateway:slo_latency_errors:ratio_rate14d"], [WINDOW, WINDOW])

    def test_no_rule_or_panel_reads_past_the_objectives_window(self):
        for module, group, rule in rules():
            with self.subTest(rule=rule.get("alert") or rule["record"]):
                self.assertLessEqual(lookback(rule["expr"]), WINDOW)
        for name, expr in dashboard_exprs():
            with self.subTest(dashboard=name, expr=expr):
                self.assertLessEqual(lookback(expr), WINDOW)

    def test_each_recording_rule_is_named_for_the_window_it_reads(self):
        for _, _, rule in rules():
            m = re.fullmatch(r"gateway:slo_[a-z]+_errors:ratio_rate(\d+[mhd])", rule.get("record", ""))
            if m:
                with self.subTest(record=rule["record"]):
                    self.assertEqual(set(ranges(rule["expr"])), {seconds(m.group(1))})

    def test_the_checker_reads_every_promql_duration(self):
        self.assertEqual(ranges('rate(x[15d]) / rate(y[5m])'), [15 * 86400, 300])
        self.assertEqual(ranges('rate(x[2w1d])'), [15 * 86400])
        self.assertEqual(ranges('max_over_time(rate(x[1h30m])[3d:5m])'), [5400, 3 * 86400])
        self.assertEqual(ranges('rate(x[90s])'), [90])
        self.assertEqual(ranges('rate(x[$__rate_interval])'), [])
        # A subquery reaches its own range plus the longest one inside it.
        self.assertEqual(lookback('max_over_time(rate(x[2d])[14d:1h])'), 16 * 86400)
        self.assertEqual(lookback('max_over_time(rate(x[2d]) [14d:1h])'), 16 * 86400)
        self.assertEqual(lookback('max_over_time(rate(x[2d])[ 14d : 1h ])'), 16 * 86400)
        self.assertEqual(lookback('max_over_time(rate(x[5m])[$__interval:])'), 300)
        self.assertEqual(lookback('max_over_time(rate(x[$__rate_interval])[1d:])'), 86400)
        self.assertEqual(lookback('max_over_time((rate(x[1h]) + rate(y[2d]))[1d:5m]) + rate(z[3d])'), 3 * 86400)
        self.assertEqual(lookback('rate(x[5m]) / rate(y[1h])'), 3600)
        with self.assertRaises(ValueError):
            ranges('rate(x[$__range])')
        for bad in ("1.5h", "5", "h", "5m5"):
            with self.subTest(duration=bad):
                with self.assertRaises(ValueError):
                    seconds(bad)

    def test_a_dashboard_reads_a_slow_group_s_series_across_its_interval(self):
        """A group that runs less often than the store's lookback leaves its series empty between
        runs to a query without a range; a dashboard bridges that with last_over_time."""
        slow = {}
        for group in groups():
            interval = seconds(group.get("interval", "1m"))
            if interval > LOOKBACK:
                for rule in group["rules"]:
                    slow[rule["record"]] = interval
        self.assertEqual(set(slow), {"gateway:slo_availability_errors:ratio_rate14d",
                                     "gateway:slo_latency_errors:ratio_rate14d"})
        read = set()
        for name, expr in dashboard_exprs():
            for record, interval in slow.items():
                for m in re.finditer(re.escape(record) + r"(\[[^\]]+\])?", expr):
                    read.add(record)
                    with self.subTest(dashboard=name, record=record):
                        self.assertTrue(m.group(1), f"{record} without a range: {expr}")
                        self.assertGreater(ranges(m.group(1))[0], interval)
                        self.assertTrue(expr[:m.start()].endswith("last_over_time("), expr)
        self.assertEqual(read, set(slow))


class BurnRateTest(unittest.TestCase):
    def test_each_objective_has_the_three_burns(self):
        names = sorted(r["alert"] for r in slo_alerts())
        self.assertEqual(names, sorted(f"Gateway{o}Budget{b}" for o in ("Availability", "Latency")
                                       for b in ("BurningFast", "Burning", "AtRisk")))

    def test_each_factor_spends_the_share_of_the_budget_its_description_names(self):
        for rule in slo_alerts():
            with self.subTest(alert=rule["alert"]):
                burn = re.search(r"Budget(\w+)$", rule["alert"]).group(1)
                factors = set(re.findall(r"\(([\d.]+) \* \(1 - gateway:slo_[a-z]+:objective\)\)", rule["expr"]))
                self.assertEqual(len(factors), 1, rule["expr"])
                factor = float(factors.pop())
                windows = re.findall(r"ratio_rate(\d+[mhd]) >", rule["expr"])
                self.assertEqual(len(windows), 2, f"a burn needs a long and a short window: {rule['expr']}")
                long, short = windows
                slo = "availability" if "Availability" in rule["alert"] else "latency"
                limit = f"({factor:g} * (1 - gateway:slo_{slo}:objective))"
                self.assertRegex(rule["expr"], rf"^gateway:slo_{slo}_errors:ratio_rate{long} > {re.escape(limit)} and "
                                 rf"gateway:slo_{slo}_errors:ratio_rate{short} > {re.escape(limit)} and "
                                 rf"sum\(increase\(.+\[{long}\]\)\) >= 10$")
                description = rule["annotations"]["description"]
                self.assertIn(f"over the last {long}, and the share over the last {short} is above the alert's threshold too", description)
                # The short window confirms the burn still runs: a twelfth of the long one or less.
                self.assertLessEqual(seconds(short) * 12, seconds(long))
                if burn in SPENDS:
                    words, share = SPENDS[burn]
                    self.assertIn(words, description)
                    self.assertAlmostEqual(factor * seconds(long) / WINDOW, share)
                    self.assertEqual(rule["labels"]["severity"], "critical")
                else:
                    # A burn of 1 spends the whole budget in exactly the window.
                    self.assertEqual(factor, 1)
                    self.assertIn("would spend the whole 14-day error budget before the window ends", description)
                    self.assertEqual(rule["labels"]["severity"], "warning")

    def test_the_fastest_burn_can_fire_at_the_loosest_objective(self):
        """At the lowest objective the settings allow, the fast burn's threshold stays below an
        error ratio of 1, so a gateway failing every request still fires it."""
        low = settings.OBJECTIVE[0]
        for rule in slo_alerts():
            factor = float(re.search(r"\(([\d.]+) \*", rule["expr"]).group(1))
            with self.subTest(alert=rule["alert"]):
                self.assertLess(factor * (1 - low), 1)

    def test_the_latency_rules_name_the_settings_bucket_as_the_store_writes_it(self):
        threshold = values.number(EXAMPLE["slo"]["latency_seconds"])
        latency = [r for _, g, r in rules() if g.startswith("gateway-slo") and "latency_errors" in r.get("record", "")]
        self.assertEqual(len(latency), 6)
        for rule in latency:
            with self.subTest(record=rule["record"]):
                self.assertEqual(re.findall(r'le="([^"]+)"', rule["expr"]), [threshold, "+Inf"])
                self.assertEqual(rule["expr"].count('method!="GET"'), 2)
        # The store writes each bound in its shortest form: 1, not 1.0.
        self.assertEqual([values.number(b) for b in settings.GATEWAY_BOUNDS],
                         ["0.001", "0.005", "0.01", "0.025", "0.05", "0.1", "0.25", "0.5", "1", "2.5",
                          "5", "10", "30", "80"])


if __name__ == "__main__":
    unittest.main()
