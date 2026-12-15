"""An approved backend must match the pinned Kubernetes release before rendering."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from platformctl.__main__ import main

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "registry.example.invalid/ops/health@sha256:" + "1" * 64


def release(name="health"):
    labels = {"app": name}
    meta = {"name": name, "namespace": "operations"}
    return [
        {"apiVersion": "v1", "kind": "Service", "metadata": meta,
         "spec": {"selector": dict(labels), "ports": [{"name": "mcp", "port": 3443}]}},
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta,
         "spec": {"selector": {"matchLabels": dict(labels)},
                  "template": {"metadata": {"labels": labels}, "spec": {
             "containers": [{"name": "server", "image": IMAGE}]}}}},
    ]


def entry(name="health"):
    return f"""
[[servers]]
name = "{name}"
namespace = "operations"
service = "{name}"
deployment = "{name}"
container = "server"
image = "{IMAGE}"
approved = true
effect = "read"
optional = true
tools = ["service_health"]
[servers.contracts.service_health]
description = "Report status."
unsigned = ["count"]
booleans = ["ready"]
[servers.contracts.service_health.choices]
state = ["up", "down"]
"""


class CatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def invoke(self, source, resources, *flags, ok=True):
        catalog = self.root / "catalog.toml"
        inventory = self.root / "release.json"
        catalog.write_text(source, encoding="utf-8")
        inventory.write_text(resources if isinstance(resources, str) else json.dumps({"apiVersion": "v1", "kind": "List", "items": resources}))
        original = (catalog.read_bytes(), inventory.read_bytes())
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(["catalog", str(catalog), "--inventory", str(inventory),
                           "--settings", str(ROOT / "config/platform.example.toml"), *flags])
        self.assertEqual((catalog.read_bytes(), inventory.read_bytes()), original)
        if ok:
            self.assertEqual(status, 0, err.getvalue())
            return json.loads(out.getvalue())
        self.assertEqual(status, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("error:", err.getvalue())
        return err.getvalue()

    def test_explicit_tag_and_digest(self):
        image = IMAGE.replace("@", ":v2.1@")
        resources = release()
        container = resources[1]["spec"]["template"]["spec"]["containers"][0]
        container["image"] = image
        self.invoke(entry().replace(IMAGE, image), resources)
        container["image"] = image[:-1] + "2"
        self.invoke(entry().replace(IMAGE, image), resources, ok=False)

    def test_service_routes_to_named_sidecar_port(self):
        for sidecar in ("containers", "initContainers"):
            with self.subTest(sidecar=sidecar):
                resources = release()
                svc = resources[0]["spec"]["ports"][0]
                svc.update(port=443, targetPort="secure")
                pod = resources[1]["spec"]["template"]["spec"]
                pod.setdefault(sidecar, []).append({
                    "name": "tls", "image": IMAGE, "restartPolicy": "Always",
                    "ports": [{"name": "secure", "containerPort": 3443}]})
                route = self.invoke(entry(), resources)
                target, = route["items"][0]["spec"]["mcp"]["targets"]
                self.assertEqual(target["static"]["port"], 443)
                if sidecar == "initContainers":
                    del pod[sidecar][-1]["restartPolicy"]
                    self.invoke(entry(), resources, ok=False)

    def test_release_mismatches_stop_both_formats(self):
        for case in ("name", "protocol", "selector", "absent", "numeric", "unknown_selector"):
            resources = release()
            deploy = resources[1]["spec"]
            port = resources[0]["spec"]["ports"][0]
            if case == "selector":
                deploy["selector"] = {"matchLabels": {"app": "different"}}
            elif case == "absent":
                del deploy["selector"]
            elif case == "unknown_selector":
                deploy["selector"] = {"matchExpressions": [{"key": "app", "operator": "Unknown"}]}
            elif case == "numeric":
                port["targetPort"] = 70000
            else:
                port["targetPort"] = "secure"
                if case == "protocol":
                    deploy["template"]["spec"]["containers"][0]["ports"] = [
                        {"name": "secure", "containerPort": 3443, "protocol": "UDP"}]
            for fmt in ("routes", "ada"):
                with self.subTest(case=case, output=fmt):
                    self.invoke(entry(), resources, "--format", fmt, ok=False)

    def test_expression_requirements(self):
        for op, key, values, ok in (
                ("In", "app", ["health"], True), ("In", "app", ["other"], False),
                ("NotIn", "app", ["other"], True), ("NotIn", "app", ["health"], False),
                ("Exists", "app", [], True), ("Exists", "absent", [], False),
                ("DoesNotExist", "absent", [], True), ("DoesNotExist", "app", [], False),
                ("Exists", "app", ["health"], False), ("In", "app", [], False)):
            with self.subTest(op=op, key=key, ok=ok):
                resources = release()
                resources[1]["spec"]["selector"] = {"matchExpressions": [
                    {"key": key, "operator": op, "values": values}]}
                self.invoke(entry(), resources, ok=ok)

    def test_selector_operand_syntax(self):
        for key, op, values in (("bad key", "DoesNotExist", []),
                                ("-name", "DoesNotExist", []),
                                ("a" * 64, "DoesNotExist", []),
                                ("example..invalid/name", "DoesNotExist", []),
                                ("Example.invalid/name", "DoesNotExist", []),
                                ("a" * 254 + "/name", "DoesNotExist", []),
                                ("example.invalid/", "DoesNotExist", []),
                                ("/name", "DoesNotExist", []),
                                ("app", "NotIn", ["invalid value"]),
                                ("app", "NotIn", ["a" * 64])):
            resources = release()
            resources[1]["spec"]["selector"] = {"matchExpressions": [
                {"key": key, "operator": op, "values": values}]}
            for fmt in ("routes", "ada"):
                with self.subTest(key=key, values=values, output=fmt):
                    self.assertIn("selector", self.invoke(entry(), resources, "--format", fmt, ok=False))
        resources = release()
        spec = resources[1]["spec"]
        key = "ops.example.invalid/Group_name.2"
        spec["template"]["metadata"]["labels"][key] = ""
        spec["selector"] = {"matchExpressions": [{"key": key, "operator": "In", "values": [""]}]}
        self.invoke(entry(), resources)

    def test_qualified_prefix_limit_applies_to_the_whole_prefix(self):
        for size in (64, 253, 254):
            resources = release()
            resources[1]["spec"]["selector"] = {"matchExpressions": [
                {"key": "a" * size + "/name", "operator": "DoesNotExist"}]}
            for fmt in ("routes", "ada"):
                with self.subTest(size=size, output=fmt):
                    self.invoke(entry(), resources, "--format", fmt, ok=size <= 253)

    def test_template_labels_independent_of_selectors(self):
        resources = release()
        resources[1]["spec"]["template"]["metadata"]["labels"]["unused"] = "-invalid"
        for fmt in ("routes", "ada"):
            self.assertIn("deployment selector", self.invoke(entry(), resources, "--format", fmt, ok=False))

    def test_invalid_service_selector_key(self):
        self.assert_invalid_service_selector({"bad key": "x"})

    def test_invalid_service_selector_value(self):
        self.assert_invalid_service_selector({"app": "-bad"})

    def assert_invalid_service_selector(self, selector):
        for fmt in ("routes", "ada"):
            with self.subTest(fmt=fmt):
                resources = release()
                resources[0]["spec"]["selector"] = selector
                self.assertIn("needs a nonempty service selector",
                              self.invoke(entry(), resources, "--format", fmt, ok=False))

    def test_invalid_selector_maps(self):
        for bad in ({"bad key": "x"}, {"app": "-bad"}):
            resources = release()
            spec = resources[1]["spec"]
            spec["selector"]["matchLabels"] = bad
            self.assertIn("deployment selector", self.invoke(entry(), resources, ok=False))

    def test_same_destination_keeps_inputs(self):
        for filename in ("catalog.toml", "release.json"):
            out = self.root / "subdir" / ".." / filename
            self.invoke(entry(), release(), "--out", str(out), ok=False)

    def test_client_alias_errors(self):
        for names in (["x.y", "x_y"], ["a" * 70]):
            source, spec = entry().split("[servers.contracts.service_health]")
            source = source.replace('["service_health"]', json.dumps(names))
            for name in names:
                source += f'[servers.contracts."{name}"]' + spec.replace(
                    "service_health.choices", f'"{name}".choices')
            self.assertIn("colliding or overlong", self.invoke(source, release(), ok=False))

    def test_inventory_accepts_only_supported_release_objects(self):
        for kind, version in (("StatefulSet", "apps/v1"), ("Pod", "v1"), ("Other", "example.invalid/v1")):
            extra = {"apiVersion": version, "kind": kind, "metadata": {"name": "other", "namespace": "operations"}}
            for fmt in ("routes", "ada"):
                with self.subTest(kind=kind, fmt=fmt):
                    self.assertIn("only Service and Deployment",
                                  self.invoke(entry(), release() + [extra], "--format", fmt, ok=False))
                    output = self.root / f"{kind}-{fmt}.json"
                    flags = ("--format", fmt, "--out", str(output))
                    self.assertIn("only Service and Deployment",
                                  self.invoke(entry(), release() + [extra], *flags, ok=False))
                    self.assertFalse(output.exists())
                    output.write_bytes(b"previous result")
                    self.assertIn("only Service and Deployment",
                                  self.invoke(entry(), release() + [extra], *flags, ok=False))
                    self.assertEqual(output.read_bytes(), b"previous result")

    def test_generated_names_fit_a_dns_label(self):
        for size in (55, 56):
            name = "a" * size
            source = entry(name).replace("service_health", "count")
            for fmt in ("routes", "ada"):
                with self.subTest(size=size, fmt=fmt):
                    if size == 56:
                        self.assertIn("generated name", self.invoke(source, release(name), "--format", fmt, ok=False))
                        continue
                    result = self.invoke(source, release(name), "--format", fmt)
                    if fmt == "routes":
                        self.assertEqual([x["metadata"]["name"] for x in result["items"]], ["catalog-" + name] * 3)
                    else:
                        self.assertEqual(result["mcp_servers"][0]["name"], name)

    def test_hyphen_and_underscore_are_distinct_client_names(self):
        prefix, contract = entry().split("[servers.contracts.service_health]")
        names = ["queue-size", "queue_size"]
        source = prefix.replace('["service_health"]', json.dumps(names))
        for name in names:
            source += f"[servers.contracts.{name}]" + contract.replace("service_health.choices", f"{name}.choices")
        result = self.invoke(source, release(), "--format", "ada")
        self.assertEqual(result["mcp_servers"][0]["tools"], names)

    def test_documented_examples_write_matching_files(self):
        for fmt in ("routes", "ada"):
            path = self.root / "sample output" / (fmt + ".json")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = main(["catalog", str(ROOT / "config/catalog.example.toml"),
                               "--inventory", str(ROOT / "tests/fixtures/catalog-release.json"),
                               "--settings", str(ROOT / "config/platform.example.toml"),
                               "--format", fmt, "--out", str(path)])
            self.assertEqual(status, 0, err.getvalue())
            self.assertTrue(path.is_file())
        routes = json.loads((self.root / "sample output/routes.json").read_text(encoding="utf-8"))
        client = json.loads((self.root / "sample output/ada.json").read_text(encoding="utf-8"))
        server, = client["mcp_servers"]
        self.assertEqual(server["url"], "https://mcp.lab.example.invalid/mcp/health")
        self.assertEqual(server["contracts"]["service_health"]["booleans"], [])
        backend, rule, policy = routes["items"]
        self.assertEqual(backend["kind"], "AgentgatewayBackend")
        self.assertEqual(rule["spec"]["rules"][0]["matches"][0]["path"]["value"], "/mcp/health")
        auth = policy["spec"]["traffic"]["jwtAuthentication"]
        self.assertEqual(auth["providers"][0]["audiences"], [server["url"]])
        self.assertEqual(auth["mcp"]["resourceMetadata"]["resource"], server["url"])

    def test_duplicate_release_fields_are_ambiguous(self):
        inventory = json.dumps({"apiVersion": "v1", "kind": "List", "items": release()})
        repeated = inventory.replace('"port": 3443', '"port": 3443, "port": 3443')
        self.assertNotEqual(repeated, inventory)
        for fmt in ("routes", "ada"):
            self.invoke(entry(), repeated, "--format", fmt, ok=False)

    def test_malformed_inventory(self):
        self.assertIn("cannot read the release JSON", self.invoke(entry(), "{", ok=False))

    def test_contract_coverage_and_types(self):
        for old, new in (('description = "Report status."', 'description = " "'),
                         ('unsigned = ["count"]', 'unsigned = ["count", "count"]'),
                         ('booleans = ["ready"]', 'booleans = ["count"]'),
                         ('booleans = ["ready"]', 'booleans = [1]'),
                         ('state = ["up", "down"]', 'state = ["up", "up"]'),
                         ('state = ["up", "down"]', 'state = [" "]'),
                         ('state = ["up", "down"]', 'state = []'),
                         ('state = ["up", "down"]', 'state = [1]'),
                         ('state = ["up", "down"]', 'state = true'),
                         ('[servers.contracts.service_health]', '[servers.contracts.other]'),
                         ('tools = ["service_health"]', 'tools = ["service_health", "more"]')):
            with self.subTest(change=new):
                self.invoke(entry().replace(old, new), release(), ok=False)
        self.invoke(entry().split("[servers.contracts")[0], release(), "--format", "ada", ok=False)
        self.invoke(entry().replace('["count"]', '[]').replace('["ready"]', '[]')
                    .replace('state = ["up", "down"]', ''), release(), ok=False)

    def test_contract_is_specific_to_each_tool(self):
        source = entry().replace('["service_health"]', '["other", "service_health"]')
        source += """
[servers.contracts.other]
description = "Read queue size."
unsigned = ["size"]
booleans = []
choices = {}
"""
        result = self.invoke(source, release(), "--format", "ada")
        server, = result["mcp_servers"]
        self.assertEqual(server["contracts"]["other"]["unsigned"], ["size"])
        self.assertEqual(server["contracts"]["service_health"]["description"], "Report status.")

    def test_routes_and_clients_match(self):
        resources = release("orders") + release()
        source = entry("orders") + entry()
        routes = self.invoke(source, resources)
        self.assertEqual(routes, self.invoke(entry() + entry("orders"), resources[::-1]))
        self.assertEqual(len(routes["items"]), 6)
        clients = self.invoke(source, resources, "--format", "ada")["mcp_servers"]
        for index, name in enumerate(("health", "orders")):
            backend, route, policy = routes["items"][3*index:3*index+3]
            target, = backend["spec"]["mcp"]["targets"]
            self.assertEqual(target["static"]["host"], f"{name}.operations.svc.cluster.local")
            self.assertEqual(target["static"]["policies"]["tls"]["mtlsCertificateRef"],
                             [{"name": "agentgateway-backend-client"}])
            rule, = route["spec"]["rules"]
            self.assertEqual(rule["backendRefs"][0]["name"], backend["metadata"]["name"])
            self.assertEqual(policy["spec"]["targetRefs"][0]["name"], route["metadata"]["name"])
            path = "/mcp/" + name
            self.assertEqual([m["path"] for m in rule["matches"]], [
                {"type": "Exact", "value": path},
                {"type": "Exact", "value": "/.well-known/oauth-protected-resource" + path}])
            url = "https://mcp.lab.example.invalid" + path
            auth = policy["spec"]["traffic"]["jwtAuthentication"]
            self.assertEqual(auth["mode"], "Strict")
            self.assertEqual(auth["providers"][0]["audiences"], [url])
            self.assertEqual(auth["mcp"]["resourceMetadata"]["resource"], url)
            self.assertEqual(clients[index], {"name": name, "url": url, "effect": "read",
                                              "tools": ["service_health"], "optional": True,
                                              "contracts": {"service_health": {
                                                  "description": "Report status.", "unsigned": ["count"],
                                                  "booleans": ["ready"], "choices": {"state": ["up", "down"]}}}})

    def test_invalid_catalog_emits_nothing(self):
        for source in ("", entry()*2, entry().replace("true", "false", 1),
                       entry().replace(IMAGE, "registry.example.invalid/app:latest"),
                       entry().replace('effect = "read"', 'effect = "write"'),
                       entry().replace('["service_health"]', '["x.y", "x_y"]'),
                       entry().replace('"service_health"', '"' + "a"*70 + '"'),
                       entry().replace("true", "1"), entry().replace("health", "Upper"),
                       entry().replace('["service_health"]', '[]'),
                       entry().replace('["service_health"]', '["x", "x"]'),
                       entry() + 'unknown = 1', entry() + entry().replace('name = "health"', 'name = "alias"')):
            with self.subTest(source=source):
                self.invoke(source, release(), ok=False)

    def test_approval_is_explicit_and_output_is_atomic(self):
        for key in ("image", "approved", "tools", "effect"):
            source = "\n".join(line for line in entry().splitlines() if not line.startswith(key + " ="))
            self.invoke(source, release(), ok=False)
        self.invoke(entry(), release(), "--out", str(self.root / "catalog.toml"), ok=False)

    def test_incomplete_or_changed_release(self):
        for resources in ([], release()[:1], release()*2, [None], release()+release("peer")[1:]):
            if len(resources) == 3:
                resources[-1]["spec"]["template"]["metadata"]["labels"]["app"] = "health"
            self.invoke(entry(), resources, ok=False)
        for key, value in (("selector", {}), ("selector", {"app": "different"}),
                           ("type", "ExternalName"), ("ports", [{"name": "mcp", "port": True}])):
            resources = release()
            resources[0]["spec"][key] = value
            self.invoke(entry(), resources, ok=False)
        resources = release()
        resources[1]["spec"]["template"]["spec"]["containers"][0]["image"] += "0"
        self.invoke(entry(), resources, "--format", "ada", ok=False)

    def test_failed_validation_preserves_existing_file(self):
        out = self.root / "routes.json"
        out.write_text("previous")
        self.invoke(entry(), [], "--out", str(out), ok=False)
        self.assertEqual(out.read_text(), "previous")
        self.invoke(entry(), release(), "--out", str(self.root / "release.json"), ok=False)
