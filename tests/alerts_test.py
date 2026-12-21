"""The alerting rules and the alerts module, rendered: every rule names only series the metrics
store receives and has a severity, a summary, a description and a unit test in which it fires;
each module's rules reach the metrics store under the name it loads; Alertmanager is reached only
by the metrics store and reads its receiver from the Secret alone (docs/decisions/0013)."""
import glob
import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from platformctl import common, values  # noqa: E402

# Rules read platform values; they are read here, as promtool checks them, with the committed
# example settings' values in their place.
EXAMPLE = common.load_toml(os.path.join(ROOT, "config", "platform.example.toml"))
MODULES = os.path.join(ROOT, "modules")
_SPEC = importlib.util.spec_from_file_location(
    "health_check", os.path.join(MODULES, "telemetry", "tests", "health_acceptance.py"))
HEALTH = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(HEALTH)
SEVERITIES = {"critical", "warning", "none"}
# The gateway's metrics the rules and dashboards read, by their exact names: each in the pinned
# gateway's metrics schema and labelled by company (the telemetry module's acceptance check reads the
# first, its tests' fixtures carry both).
GATEWAY_METRICS = {"agentgateway_requests_total", "agentgateway_request_duration_seconds_bucket"}
# Every job a rule may select: the gateway's scrape and the health jobs.
JOBS = {"gateway", "identity-volume", *HEALTH.JOBS}
VOLUME_METRICS = {"kubelet_volume_stats_available_bytes", "kubelet_volume_stats_capacity_bytes"}
WORDS = {"and", "or", "unless", "bool", "offset", "by", "without", "on", "ignoring", "group_left",
         "group_right", "inf", "nan"}


def rules_files():
    """{module: path} for every module with alerting rules."""
    found = {}
    for path in sorted(glob.glob(os.path.join(MODULES, "*", "base", "rules.json"))):
        found[os.path.basename(os.path.dirname(os.path.dirname(path)))] = path
    return found


def rules():
    """(module, group, rule) for every alerting and recording rule."""
    for module, path in rules_files().items():
        with open(path, encoding="utf-8") as f:
            text = values.substitute(f.read(), EXAMPLE)
        for group in json.loads(text)["groups"]:
            for rule in group["rules"]:
                yield module, group["name"], rule


def alerts():
    return ((m, g, r) for m, g, r in rules() if "alert" in r)


def label(rule):
    return rule.get("alert") or rule["record"]


# The series the rules record themselves, which other rules and the dashboards read.
RECORDED = {r["record"] for _, _, r in rules() if "record" in r}


def names(expr):
    """The metric names an expression selects: bare names and `__name__` matchers. Anything that
    could select other series is a "regex": a `__name__` matcher other than `=`, or a selector with
    no metric name, which selects by its labels alone."""
    selected = []
    for m in re.finditer(r'__name__\s*(=~|!~|!=|=)\s*"([^"]*)"', expr):
        selected.append(("name" if m.group(1) == "=" else "regex", m.group(2)))
    text = re.sub(r'"(\\.|[^"\\])*"', '""', expr)          # strings
    for m in re.finditer(r"\{[^}]*\}", text):
        # Named when a metric name, not an operator such as `or`, stands right before it.
        before = re.search(r"(?<![\w.])([A-Za-z_:][\w:]*)\s*$", text[:m.start()])
        named = before and before.group(1).lower() not in WORDS
        if not named and "__name__" not in m.group(0):
            selected.append(("regex", m.group(0)))
    text = re.sub(r"\{[^}]*\}", "", text)                   # label matchers
    text = re.sub(r"\[[^\]]*\]", "", text)                  # ranges
    text = re.sub(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", text)
    for m in re.finditer(r"(?<![\w.])([A-Za-z_:][\w:]*)\b(?!\s*\()", text):
        word = m.group(1)
        if word.lower() not in WORDS:
            selected.append(("name", word))
    return selected


def received(name):
    """A series the metrics store receives: a scrape's own (`up`, `scrape_*`), one of the gateway's
    listed above, or a health job's family."""
    if name in HEALTH.SCRAPE or name in GATEWAY_METRICS or name in VOLUME_METRICS:
        return True
    return any(HEALTH.family(job).fullmatch(name) for job in HEALTH.JOBS)


def allowed(name):
    """A series a rule may read: one the store receives, or one a rule records."""
    return received(name) or name in RECORDED


def render(module):
    r = subprocess.run(["kubectl", "kustomize", os.path.join(MODULES, module, "profiles", "local")],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise AssertionError(f"kubectl kustomize {module}: {r.stderr}")
    return r.stdout.split("\n---\n")


def one(docs, kind, name):
    found = [d for d in docs if re.search(rf"^kind: {kind}$", d, re.M)
             and re.search(rf"^  name: {re.escape(name)}(-[a-z0-9]{{10}})?$", d, re.M)]
    assert len(found) == 1, (kind, name, len(found))
    return found[0]


class RulesTest(unittest.TestCase):
    def test_there_are_rules_for_the_gateway_the_components_and_the_watchdog(self):
        alerts = {r["alert"] for _, _, r in globals()["alerts"]()}
        for name in ("Watchdog", "GatewayMetricsMissing", "GatewayErrors", "ComponentMissing", "ComponentDown",
                     "CollectorDroppingData", "LogStoreRetentionStalled", "TraceStoreRetentionStalled",
                     "TraceStoreFlushFailing", "AlertManagerNotFound"):
            self.assertIn(name, alerts)

    def test_each_rule_has_a_unique_name_a_severity_a_summary_and_a_description(self):
        seen = set()
        for module, group, rule in alerts():
            with self.subTest(module=module, alert=rule.get("alert")):
                self.assertEqual(set(rule) - {"for"}, {"alert", "expr", "labels", "annotations"})
                self.assertNotIn(rule["alert"], seen)
                seen.add(rule["alert"])
                self.assertRegex(rule["alert"], r"^[A-Z][A-Za-z]+$")
                self.assertEqual(set(rule["labels"]), {"severity"})
                self.assertIn(rule["labels"]["severity"], SEVERITIES)
                self.assertEqual(set(rule["annotations"]), {"summary", "description"})
                for text in rule["annotations"].values():
                    self.assertRegex(text, r"^[A-Z{].*[.]$")
                if "for" in rule:
                    self.assertRegex(rule["for"], r"^\d+[mh]$")

    def test_each_recording_rule_has_a_unique_level_metric_operation_name(self):
        seen = set()
        for module, group, rule in rules():
            if "record" not in rule:
                continue
            with self.subTest(record=rule["record"]):
                self.assertEqual(set(rule), {"record", "expr"})
                self.assertRegex(rule["record"], r"^[a-z]+:[a-z_]+:[a-z0-9_]+$")
                self.assertNotIn(rule["record"], seen)
                seen.add(rule["record"])
                self.assertFalse(received(rule["record"]), "a recorded name must not be a received series")

    def test_each_rule_names_only_series_the_store_receives(self):
        for module, group, rule in rules():
            with self.subTest(rule=label(rule)):
                for kind, name in names(rule["expr"]):
                    if kind == "regex":
                        self.fail(f"{label(rule)}: a name regex ({name}) can match series nobody checked")
                    if name == "ALERTS":
                        continue  # the rule engine's own; test_alerts_reads_name_a_defined_alert checks it
                    self.assertTrue(allowed(name), f"{label(rule)}: {name} is not a series the store receives")

    def test_alerts_reads_name_a_defined_alert(self):
        defined = {r["alert"] for _, _, r in rules() if "alert" in r}
        for module, group, rule in rules():
            for selector in re.findall(r"\bALERTS\{([^}]*)\}", rule["expr"]):
                with self.subTest(rule=label(rule), selector=selector):
                    alertname = re.findall(r'alertname\s*=\s*"([^"]*)"', selector)
                    self.assertEqual(len(alertname), 1, "ALERTS must name one alert with alertname=")
                    self.assertIn(alertname[0], defined)
                    self.assertIn('alertstate="firing"', selector.replace(" ", ""))
            self.assertNotRegex(rule["expr"], r"\bALERTS\b(?!\{)", f"{label(rule)}: a bare ALERTS reads every alert")

    def test_each_rule_selects_only_jobs_that_exist(self):
        for module, group, rule in rules():
            for op, value in re.findall(r'\bjob\s*(=~|=)\s*"([^"]*)"', rule["expr"]):
                with self.subTest(rule=label(rule), job=value):
                    self.assertTrue(set(value.split("|") if op == "=~" else [value]) <= JOBS)

    def test_the_name_reader_finds_names_and_skips_the_rest(self):
        self.assertEqual(names('sum by (receiver) (rate(otelcol_x_total{job="a", y=~"b|c"}[5m])) > 0 or up == 0'),
                         [("name", "otelcol_x_total"), ("name", "up")])
        self.assertEqual(names('max_over_time(a[3h]) and on (instance) count_over_time(up[3h]) >= 300'),
                         [("name", "a"), ("name", "up")])
        self.assertEqual(names('{__name__=~"x_.+"}'), [("regex", "x_.+")])
        self.assertEqual(names('{__name__="up"}'), [("name", "up")])
        # Beside an allowed name, a negative name matcher or a nameless selector still selects others.
        self.assertIn(("regex", "^up$"), names('up + {__name__!~"^up$", job=~".+"}'))
        self.assertIn(("regex", "up"), names('up + {__name__!="up"}'))
        self.assertIn(("regex", '{job=~""}'), names('up + {job=~".+"}'))
        self.assertIn(("regex", '{job=~""}'), names('up or {job=~".+"}'))
        self.assertIn(("regex", '{job=""}'), names('up unless{job="a"}'))
        self.assertEqual(names('up {job="a"}'), [("name", "up")])
        self.assertEqual(names("vector(1)"), [])
        self.assertFalse(allowed("loki_distributor_lag_ms_total"))
        self.assertFalse(allowed("agentgateway_requests_total{"))
        self.assertFalse(allowed("agentgateway_request_total"))
        self.assertTrue(allowed("scrape_samples_post_metric_relabeling"))
        self.assertTrue(allowed("tempodb_retention_duration_seconds_count"))

    def test_each_alert_fires_in_a_unit_test_of_its_module(self):
        for module, path in rules_files().items():
            test = os.path.join(MODULES, module, "tests", "rules-test.yml")
            self.assertTrue(os.path.exists(test), f"{module}: no tests/rules-test.yml")
            with open(test, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("  - ../base/rules.json\n", text)
            firing = {m.group(1) for m in re.finditer(
                r"alertname: (\w+)\n\s+exp_alerts:\n\s+- exp_labels:", text)}
            with open(path, encoding="utf-8") as f:
                mine = {r["alert"] for g in json.load(f)["groups"] for r in g["rules"] if "alert" in r}
            self.assertEqual(mine - firing, set(), f"{module}: alerts without a firing test")


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = {m: render(m) for m in ("alerts", "metrics", "telemetry")}

    def test_each_modules_rules_reach_the_store_under_the_name_it_loads(self):
        modules = list(rules_files())
        self.assertLessEqual({"alerts", "telemetry"}, set(modules))
        for module in modules:
            with self.subTest(module=module):
                docs = self.docs.get(module) or render(module)
                doc = one(docs, "ConfigMap", f"rules-{module}")
                self.assertRegex(doc, rf"\n  name: rules-{module}\n  namespace: metrics$")
                # The whole file, as the store reads it.
                body = re.search(rf"(?ms)^data:\n  {module}\.yml: \|\n(.*?)^kind: ", doc).group(1)
                with open(rules_files()[module], encoding="utf-8") as f:
                    self.assertEqual(json.loads(re.sub(r"(?m)^    ", "", body)), json.load(f))
        sts = one(self.docs["metrics"], "StatefulSet", "prometheus")
        projected = re.findall(r"- configMap:\n\s+name: (rules-[a-z-]+)\n\s+optional: true\n", sts)
        self.assertEqual(projected, [f"rules-{m}" for m in modules])
        self.assertRegex(sts, r"- mountPath: /etc/prometheus-rules\n\s+name: rules\n\s+readOnly: true\n")
        self.assertIn("- --config.auto-reload\n", sts)

    def test_the_store_loads_the_rules_and_finds_alertmanager_by_its_service(self):
        config = one(self.docs["metrics"], "ConfigMap", "prometheus-config")
        self.assertIn("    rule_files:\n      - /etc/prometheus-rules/*.yml\n", config)
        self.assertRegex(config, r"- names: \[alertmanager\.alerts\.svc\]\n\s+type: A\n\s+port: 9093\n")
        svc = one(self.docs["alerts"], "Service", "alertmanager")
        self.assertIn("\n  namespace: alerts\n", svc)
        self.assertRegex(svc, r"- name: http\n    port: 9093\n")

    def test_only_the_metrics_store_reaches_alertmanager(self):
        # And it reaches only DNS and TCP 443 outside the private ranges, for the receivers (decision 0019).
        doc = one(self.docs["alerts"], "NetworkPolicy", "alertmanager")
        self.assertEqual(doc[doc.index("spec:"):].rstrip(), """spec:
  egress:
  - ports:
    - port: 53
      protocol: UDP
    - port: 53
      protocol: TCP
    to:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: kube-system
      podSelector:
        matchLabels:
          k8s-app: kube-dns
  - ports:
    - port: 443
      protocol: TCP
    to:
    - ipBlock:
        cidr: 0.0.0.0/0
        except:
        - 10.0.0.0/8
        - 100.64.0.0/10
        - 127.0.0.0/8
        - 169.254.0.0/16
        - 172.16.0.0/12
        - 192.168.0.0/16
    - ipBlock:
        cidr: ::/0
        except:
        - ::1/128
        - fc00::/8
        - fd00::/9
        - fd80::/9
        - fe80::/10
  ingress:
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: metrics
      podSelector:
        matchLabels:
          app: prometheus
    ports:
    - port: 9093
      protocol: TCP
  podSelector:
    matchLabels:
      app: alertmanager
  policyTypes:
  - Ingress
  - Egress""")

    def test_the_receivers_addresses_come_only_from_the_users_secret(self):
        config = one(self.docs["alerts"], "ConfigMap", "alertmanager-config")
        self.assertNotRegex(config, r"\burl:|https?://|api_url|_key|token|password")
        self.assertEqual(re.findall(r"url_file: (\S+)", config),
                         ["/etc/alertmanager/receiver/url", "/etc/alertmanager/receiver/watchdog-url",
                          "/etc/alertmanager/receiver/url"])
        self.assertIn("""- matchers: ['alertname="Watchdog"']\n          receiver: watchdog\n""", config)
        # The acceptance check's alert goes to the user's address under a receiver of its own, and
        # Alertmanager counts requests per receiver, so the check reads its own.
        self.assertIn("""- matchers: ['alertname="AlertPathTest"']\n          receiver: acceptance\n""", config)
        self.assertIn("- --enable-feature=receiver-name-in-metrics\n", one(self.docs["alerts"], "StatefulSet", "alertmanager"))
        sts = one(self.docs["alerts"], "StatefulSet", "alertmanager")
        self.assertRegex(sts, r"- name: receiver\n\s+secret:\n\s+items:\n\s+- key: url\n\s+path: url\n"
                              r"\s+- key: watchdog-url\n\s+path: watchdog-url\n\s+secretName: alertmanager-receiver\n")
        self.assertNotIn("optional", sts)
        self.assertRegex(sts, r"- mountPath: /etc/alertmanager/receiver\n\s+name: receiver\n\s+readOnly: true\n")

    def test_alertmanager_runs_locked_down_and_pinned(self):
        sts = one(self.docs["alerts"], "StatefulSet", "alertmanager")
        self.assertRegex(sts, r"image: quay\.io/prometheus/alertmanager:v[\d.]+@sha256:[0-9a-f]{64}\n")
        for line in ("automountServiceAccountToken: false", "runAsNonRoot: true", "readOnlyRootFilesystem: true",
                     "allowPrivilegeEscalation: false", "- --cluster.listen-address=\n"):
            self.assertIn(line, sts)
        self.assertRegex(sts, r"limits:\n\s+memory: 256Mi")


if __name__ == "__main__":
    unittest.main()
