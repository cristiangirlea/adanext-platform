"""Offline checks for trusted, dedicated MCP audit exports."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

from modules.gateway.tests import workstation as fixture, workstation_probe as rpc
from modules.telemetry.admin import mcp_audit as audit
from modules.telemetry.tests import audit as trial, audit_probe


ISSUER = trial.ISSUER
COMPANIES = set(trial.ACTORS)
CONSOLE = b"request tools/call\n" * 3


def call(company="north", outcome="success", status=200, **extra):
    attrs = {
        "mcp.method.name": "tools/call", "audit.company": company, "audit.user": trial.ACTORS[company],
        "audit.issuer": ISSUER, "audit.outcome": outcome, "mcp.target": "inventory",
        "gen_ai.tool.name": "lookup", "http.response.status_code": status, **extra,
    }
    return {"timeUnixNano": "1711000000000000000", "body": {"stringValue": "private text"},
            "attributes": [{"key": k, "value": {"intValue" if type(v) is int else "stringValue": str(v)}}
                           for k, v in attrs.items()]}


def scope(*records):
    return {"logRecords": list(records)}


def export(*records):
    return json.dumps({"resourceLogs": [{"scopeLogs": [scope(*records)]}]}).encode()


def prepare(raw):
    return audit.prepare(raw, issuer=ISSUER, companies=COMPANIES)


def samples():
    return [call(), call("south", "tool_error"), call(outcome="unknown", **{"mcp.error.code": -32602})]


class AuditTests(unittest.TestCase):
    def test_projection_is_separate_ordered_and_deterministic(self):
        first, second, third = samples()
        first["attributes"].append({"key": "mcp.session.id", "value": {"stringValue": "private id"}})
        raw = json.dumps({"resourceLogs": [{"scopeLogs": [scope(first), scope(second)]},
                                           {"scopeLogs": [scope(third)]}]}).encode()
        north, south = prepare(raw)
        self.assertEqual((north, south), prepare(export(first, second, third)))
        self.assertEqual([north.company, south.company], ["north", "south"])
        expected = {"time_unix_nano": first["timeUnixNano"], "subject": trial.ACTORS["north"],
                    "target": "inventory", "tool": "lookup", "http_status": 200, "outcome": "success"}
        self.assertEqual(json.loads(north.data), {"version": 1, "issuer": ISSUER, "company": "north",
                                                 "calls": [expected, dict(expected, outcome="protocol_error")]})
        self.assertEqual(json.loads(south.data)["calls"],
                         [dict(expected, subject=trial.ACTORS["south"], outcome="tool_error")])
        for batch in (north, south):
            self.assertNotIn(b"private", batch.data)
            self.assertTrue(audit.verify(batch.data, company=batch.company, issuer=ISSUER, receipt=batch.receipt))

    def test_receipt_binds_order_scope_and_exact_bytes(self):
        a, b = call(), call(outcome="unknown")
        batch, = prepare(export(a, b))
        for data, company, issuer in [(batch.data[:-1], "north", ISSUER), (batch.data, "south", ISSUER),
                                      (batch.data, "north", ISSUER + "/other"),
                                      (prepare(export(b, a))[0].data, "north", ISSUER),
                                      (batch.data.replace(b"lookup", b"search"), "north", ISSUER)]:
            self.assertFalse(audit.verify(data, company=company, issuer=issuer, receipt=batch.receipt))

    def test_outcome_precedence_and_no_inferred_success(self):
        records = [call(status=503), call(status=401, **{"mcp.error.code": -1}), call(status=302),
                   call(outcome="unknown"), call(**{"mcp.error.code": 0})]
        batch, = prepare(export(*records))
        self.assertEqual([row["outcome"] for row in json.loads(batch.data)["calls"]],
                         ["gateway_error", "gateway_error", "unknown", "unknown", "protocol_error"])

    def test_every_required_field_checked_before_any_company_returned(self):
        for pair in call()["attributes"]:
            record = call("south")
            record["attributes"] = [p for p in record["attributes"] if p["key"] != pair["key"]]
            with self.subTest(field=pair["key"]), self.assertRaises(audit.Invalid):
                prepare(export(call(), record))

    def test_no_fallback_identity_or_untrusted_input(self):
        for k, v in [("audit.company", "unknown"), ("audit.company", "west"), ("audit.issuer", ISSUER + "/other"),
                     ("mcp.method.name", "tools/list"), ("audit.user", "private text"), ("mcp.target", "bad target"),
                     ("audit.outcome", "ok"), ("gen_ai.tool.name", "lookup?item"), ("mcp.error.code", "1"),
                     ("http.response.status_code", "200"), ("http.response.status_code", 600)]:
            with self.subTest(field=k), self.assertRaises(audit.Invalid) as raised:
                prepare(export(call(**{k: v})))
            self.assertNotIn("private", str(raised.exception))
        for issuer, companies in [(ISSUER, set()), (ISSUER, ["north"]), (ISSUER, {"north", "unknown"}),
                                  (ISSUER, {"north", "-invalid"}), ("https://.", COMPANIES),
                                  ("https://host:99999", COMPANIES), ("http://host", COMPANIES)]:
            with self.assertRaises(audit.Invalid):
                audit.prepare(export(call(**{"audit.issuer": issuer})), issuer=issuer, companies=companies)

    def test_malformed_incomplete_and_duplicate_input(self):
        for raw in [b"", b"\xff", b"[]", b"null", b'{"resourceLogs":[null]}', export(),
                    export(None), export(dict(call(), attributes=[None])),
                    export(dict(call(), attributes=call()["attributes"] * 2)),
                    export(call()).replace(b'"resourceLogs":', b'"resourceLogs":[],"resourceLogs":'),
                    export(call()).replace(b'"200"', b'"200","stringValue":"200"'),
                    export(call()).replace(b'"200"', b'NaN')]:
            with self.assertRaises(audit.Invalid):
                prepare(raw)
        for key, values in [("timeUnixNano", [None, "0", "01", 1, str(2**64)]),
                            ("droppedAttributesCount", [1, False, "0"])]:
            for value in values:
                with self.assertRaises(audit.Invalid):
                    prepare(export(dict(call(), **{key: value})))

    def test_rejects_malformed_extra_attributes_and_dropped_context(self):
        for value in (None, {}, {"stringValue": 2}, {"intValue": "one"}, {"boolValue": 1},
                      {"stringValue": "ok", "boolValue": True}, {"arrayValue": {"values": [None]}},
                      {"kvlistValue": {"values": [{"key": "x"}]}}, {"bytesValue": "!"}):
            last = call("south")
            last["attributes"].append({"key": "extra", "value": value})
            with self.subTest(value=value), self.assertRaises(audit.Invalid):
                prepare(export(call(), last))
        for level in ("resource", "scope"):
            for extra in ({"droppedAttributesCount": 1}, {"attributes": [{"key": "x", "value": None}]}):
                data = json.loads(export(call(), call("south")))
                resource = data["resourceLogs"][0]
                parent = resource if level == "resource" else resource["scopeLogs"][0]
                parent[level] = extra
                with self.subTest(level=level, extra=extra), self.assertRaises(audit.Invalid):
                    prepare(json.dumps(data).encode())

    def test_well_formed_extras_are_discarded(self):
        record = call()
        for i, value in enumerate([{"boolValue": True}, {"doubleValue": 1.5}, {"bytesValue": "YQ=="},
                                   {"arrayValue": {"values": [{"stringValue": "private"}]}},
                                   {"kvlistValue": {"values": [{"key": "x", "value": {"intValue": "-1"}}]}}]):
            record["attributes"].append({"key": str(i), "value": value})
        self.assertEqual(prepare(export(record)), prepare(export(call())))

    def test_attribute_depth_and_numeric_boundaries(self):
        def event(value):
            record = call()
            record["attributes"].append({"key": "extra", "value": value})
            return export(record)

        nested = {"intValue": str(2**63 - 1)}
        for _ in range(16):
            nested = {"arrayValue": {"values": [nested]}}
        self.assertEqual(prepare(event(nested)), prepare(export(call())))
        for value in ({"arrayValue": {"values": [nested]}}, {"intValue": str(2**63)},
                      {"doubleValue": 10**400}, {"doubleValue": True}):
            with self.assertRaises(audit.Invalid):
                prepare(event(value))

    def test_empty_collection_still_counts_towards_nesting_limit(self):
        for kind in ("arrayValue", "kvlistValue"):
            value = {kind: {}}
            for _ in range(15):
                value = {"arrayValue": {"values": [value]}}
            record = call()
            record["attributes"].append({"key": "extra", "value": value})
            self.assertEqual(prepare(export(record)), prepare(export(call())))
            record["attributes"][-1]["value"] = {"arrayValue": {"values": [value]}}
            with self.subTest(kind=kind), self.assertRaises(audit.Invalid):
                prepare(export(record))

    def test_bounds_apply_to_full_export(self):
        raw = export(call())
        self.assertEqual(prepare(raw.ljust((4 * 1024 * 1024))), prepare(raw))
        with self.assertRaises(audit.Invalid):
            prepare(raw.ljust((4 * 1024 * 1024) + 1))
        records = [call()] * 2048
        self.assertEqual(len(json.loads(prepare(export(*records))[0].data)["calls"]), 2048)
        with self.assertRaises(audit.Invalid):
            prepare(export(*records, call("south")))


class TrialTests(unittest.TestCase):
    def test_console_and_export_are_distinct(self):
        policy = audit.access_log(14317)
        destination = policy["otlp"]
        self.assertEqual(destination["host"], "127.0.0.1:14317")
        self.assertEqual(destination["filter"], 'mcp.methodName == "tools/call"')
        self.assertNotIn("add", policy)
        self.assertEqual(destination["fields"]["add"]["audit.user"], "jwt.sub")
        for name in ("jwt.sub", "agentgateway.user", "mcp.session.id", "mcp.error.message", "url.query"):
            self.assertIn(name, policy["remove"])
            self.assertIn(name, destination["fields"]["remove"])
        for port in (None, 1023, 65536, "14317"):
            with self.assertRaises(audit.Invalid):
                audit.access_log(port)

    def test_trial_requires_matching_observations_and_redaction(self):
        a, b, c = samples()
        exports = [export(a, b).decode(), export(c).decode()]
        trial.check(exports, CONSOLE)
        for console in (b"", CONSOLE + b"sample-invalid", CONSOLE + b"request mcp.session.id",
                        CONSOLE + trial.ACTORS["north"].encode()):
            with self.assertRaises(fixture.Failed):
                trial.check(exports, console)
        for bad in ([a, b], [a, b, a], [a, b, c, c], [call(**{"jwt.sub": "extra"}), b, c]):
            with self.assertRaises(fixture.Failed):
                trial.check([export(*bad).decode()], CONSOLE)
        with patch.object(audit, "verify", return_value=False), self.assertRaises(fixture.Failed):
            trial.check(exports, CONSOLE)

    def test_argument_must_not_appear_in_console_export_or_batch(self):
        a, b, c = samples()
        marker = b"sample-argument"
        exports = [export(a, b, c).decode()]
        with self.assertRaises(fixture.Failed):
            trial.check(exports, CONSOLE + marker)
        a["body"]["stringValue"] = marker.decode()
        with self.assertRaises(fixture.Failed):
            trial.check([export(a, b, c).decode()], CONSOLE)
        batch = audit.Batch("north", marker, "test")
        with patch.object(audit, "prepare", return_value=(batch,)), \
                self.assertRaisesRegex(fixture.Failed, "check batch content"):
            trial.check(exports, CONSOLE)

    def test_protocol_error_requires_matching_id_and_code(self):
        obj = {"jsonrpc": "2.0", "id": 4, "error": {"code": -32602, "message": "sample-invalid"}}
        with self.assertRaises(rpc.ProtocolError) as caught:
            rpc.parse("application/json", json.dumps(obj).encode(), 4)
        self.assertEqual(caught.exception.code, -32602)
        for change in ({"id": 5}, {"result": {}}, {"error": {}}, {"error": {"code": True}}):
            with self.assertRaises(rpc.Failure) as bad:
                rpc.parse("application/json", json.dumps(dict(obj, **change)).encode(), 4)
            self.assertNotIsInstance(bad.exception, rpc.ProtocolError)

    def test_sample_requires_the_expected_protocol_error(self):
        client = rpc.Client("sample", None)
        with patch.object(client, "post", return_value={}), self.assertRaisesRegex(rpc.Failure, "protocol"):
            audit_probe.check_protocol(client, rpc)
        with patch.object(client, "post", side_effect=rpc.ProtocolError(-32601)), \
                self.assertRaisesRegex(rpc.Failure, "protocol"):
            audit_probe.check_protocol(client, rpc)
        with patch.object(client, "post", side_effect=rpc.ProtocolError(-32602)):
            audit_probe.check_protocol(client, rpc)

    def test_gateway_console_is_opt_in(self):
        with patch.object(fixture, "docker", return_value=b"a" * 64) as docker:
            for options, driver in [({}, "none"), ({"capture_console": True}, "local")]:
                fixture.create("sample", "none", fixture.GATEWAY, **options)
                args = docker.call_args.args
                self.assertEqual(args[args.index("--log-driver") + 1], driver)

    def test_cleanup_includes_failed_start_and_diagnostics_are_generic(self):
        for count in (1, 2, 3):
            failure = fixture.Failed("private text")
            with patch.object(trial, "settings", return_value=({}, b"sample")), \
                    patch.object(fixture, "create", side_effect=["id"] * (count - 1) + [failure]), \
                    patch.object(fixture, "docker"), patch.object(fixture, "cleanup") as cleanup, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(trial.main(), 1)
                self.assertNotIn("private", err.getvalue())
                self.assertEqual([args.args[0].split("-")[-1] for args in cleanup.call_args_list],
                                 ["gateway", "collector", "probe"][:count][::-1])
