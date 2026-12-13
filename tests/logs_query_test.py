"""The log store's query port (modules/logs/base/loki-query.conf): a proxy in Loki's pod that passes
Loki's read API, GET only, so a reader (the dashboards module's Grafana) cannot change the store."""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF = os.path.join(ROOT, "modules", "logs", "base", "loki-query.conf")

# What Grafana's log data source asks for: queries, labels and their values, series, stats and
# volume, detected labels and fields, patterns, and the version.
READ = ["/loki/api/v1/query", "/loki/api/v1/query_range", "/loki/api/v1/labels", "/loki/api/v1/label/job/values",
        "/loki/api/v1/series", "/loki/api/v1/index/stats", "/loki/api/v1/index/volume",
        "/loki/api/v1/index/volume_range", "/loki/api/v1/detected_labels", "/loki/api/v1/detected_fields",
        "/loki/api/v1/detected_field/url_path/values", "/loki/api/v1/patterns", "/loki/api/v1/format_query",
        "/loki/api/v1/status/buildinfo"]
# What changes or exposes the store, and near misses of the read paths.
OTHER = ["/flush", "/config", "/ring", "/services", "/ready", "/metrics", "/ingester/shutdown",
         "/ingester/prepare_shutdown", "/loki/api/v1/push", "/loki/api/v1/delete", "/loki/api/v1/tail",
         "/otlp/v1/logs", "/loki/api/v1/labels/x", "/loki/api/v1/query/", "/loki/api/v1/label/job",
         "/loki/api/v1/label/a/b/values", "/x/loki/api/v1/query", "/loki/api/v1/queryx"]


class ConfigTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(CONF, encoding="utf-8") as f:
            cls.text = f.read()
        code = re.sub(r"#.*", "", cls.text)
        cls.locations = re.findall(r'location\s+(~\s+"([^"]+)"|/)\s*\{(.*?)\n    \}', code, re.S)
        cls.guard = re.search(r'if \(\$request_uri ~ "([^"]+)"\) \{\s*return 400;\s*\}', code)
        cls.code = code

    def read_pattern(self):
        return [pattern for _, pattern, _ in self.locations if pattern][0]

    def test_one_server_on_the_query_port_with_two_locations(self):
        self.assertEqual(self.code.count("server {"), 1)
        self.assertEqual(re.findall(r"listen\s+([^;]+);", self.code), ["3102"])
        self.assertEqual(len(self.locations), 2)
        self.assertEqual(self.code.count("location"), 2)
        # Everything but the read API is refused.
        default = [body for head, _, body in self.locations if head == "/"][0]
        self.assertEqual(default.split(), ["return", "403;"])

    def test_the_read_location_passes_get_only_to_loki_in_the_pod(self):
        body = [body for _, pattern, body in self.locations if pattern][0]
        self.assertRegex(body, r"limit_except GET \{\s*deny all;\s*\}")
        self.assertEqual(re.findall(r"proxy_pass\s+([^;]+);", self.code), ["http://127.0.0.1:3100"])
        self.assertNotIn("proxy_method", self.code)

    def test_it_passes_grafanas_reads_and_nothing_else(self):
        # nginx searches the path with the pattern, unanchored unless the pattern anchors itself.
        pattern = re.compile(self.read_pattern())
        for path in READ:
            with self.subTest(path=path):
                self.assertTrue(pattern.search(path))
        for path in OTHER:
            with self.subTest(path=path):
                self.assertFalse(pattern.search(path))

    def test_paths_nginx_would_rewrite_are_refused_before_matching(self):
        # The path is forwarded as sent, so it must be the path nginx matched.
        self.assertIsNotNone(self.guard)
        guard = re.compile(self.guard.group(1))
        for uri in ("/loki/api/v1/labels%2F..%2F..%2Fflush", "/loki/api/v1//labels", "/loki/api/v1/./labels",
                    "/loki/api/v1/../../flush", "/loki/api/v1/label/%6Aob/values"):
            with self.subTest(uri=uri):
                self.assertTrue(guard.search(uri))
        for uri in ("/loki/api/v1/query_range?query=%7Bjob%3D%22a%22%7D&start=1.5",
                    "/loki/api/v1/detected_field/url.path/values"):
            with self.subTest(uri=uri):
                self.assertFalse(guard.search(uri))

    def test_nginx_writes_only_under_tmp_and_logs_no_request(self):
        self.assertIn("pid /tmp/nginx.pid;", self.code)
        # No answer is spilled to /tmp: its small volume is the pod's, and filling it evicts Loki.
        self.assertRegex(self.code, r"(?m)^  proxy_max_temp_file_size 0;$")
        for path in re.findall(r"_temp_path\s+([^;]+);", self.code):
            self.assertTrue(path.startswith("/tmp/"), path)
        self.assertEqual(len(re.findall(r"_temp_path", self.code)), 5)
        self.assertIn("access_log off;", self.code)
        self.assertIn("server_tokens off;", self.code)
        self.assertNotIn("${", self.text)


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = rendered.render(os.path.join(ROOT, "modules", "logs", "profiles", "local"))
        cls.sts = rendered.find(cls.docs, "StatefulSet", "loki", "logs")
        cls.pod = cls.sts["spec"]["template"]["spec"]
        cls.query = [c for c in cls.pod["containers"] if c["name"] == "query"][0]

    def test_the_proxy_is_pinned_runs_the_shipped_config_and_is_locked_down(self):
        q = self.query
        self.assertRegex(q["image"], r"^nginxinc/nginx-unprivileged:[\w.-]+@sha256:[0-9a-f]{64}$")
        # Its own config, without the image's start-up scripts.
        self.assertEqual(q["command"], ["nginx", "-c", "/etc/nginx/query/nginx.conf"])
        self.assertNotIn("args", q)
        self.assertEqual(q["ports"], [{"name": "query", "containerPort": 3102}])
        sc = q["securityContext"]
        self.assertIs(self.pod["securityContext"]["runAsNonRoot"], True)
        self.assertNotEqual(sc["runAsUser"], 0)
        self.assertIs(sc["readOnlyRootFilesystem"], True)
        self.assertIs(sc["allowPrivilegeEscalation"], False)
        self.assertEqual(sc["capabilities"]["drop"], ["ALL"])
        self.assertIn("memory", q["resources"]["limits"])
        self.assertIs(self.pod["automountServiceAccountToken"], False)

    def test_it_reads_the_shipped_config_and_writes_only_to_its_own_tmp(self):
        mounts = {m["name"]: m for m in self.query["volumeMounts"]}
        self.assertEqual(set(mounts), {"query-config", "query-tmp"})
        self.assertEqual(mounts["query-config"]["mountPath"], "/etc/nginx/query")
        self.assertIs(mounts["query-config"]["readOnly"], True)
        self.assertEqual(mounts["query-tmp"]["mountPath"], "/tmp")
        volumes = {v["name"]: v for v in self.pod["volumes"]}
        self.assertIn("sizeLimit", volumes["query-tmp"]["emptyDir"])
        cm = rendered.find(self.docs, "ConfigMap", "loki-query", "logs")
        self.assertEqual(volumes["query-config"]["configMap"], {"name": cm["metadata"]["name"]})
        with open(CONF, encoding="utf-8") as f:
            self.assertEqual(cm["data"], {"nginx.conf": f.read()})

    def test_the_service_serves_the_query_port_and_only_grafana_is_admitted_there(self):
        service = rendered.find(self.docs, "Service", "loki", "logs")
        self.assertIn({"name": "query", "port": 3102, "targetPort": "query"}, service["spec"]["ports"])
        policy = rendered.find(self.docs, "NetworkPolicy", "loki", "logs")
        on = {}
        for rule in policy["spec"]["ingress"]:
            for peer in rule["from"]:
                app = peer["podSelector"]["matchLabels"]["app"]
                on.setdefault(app, set()).update(p["port"] for p in rule["ports"])
        self.assertEqual(on, {"otel-collector": {3100}, "grafana": {3102}})


if __name__ == "__main__":
    unittest.main()
