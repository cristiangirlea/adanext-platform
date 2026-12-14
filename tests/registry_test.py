import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

from platformctl import registry
from platformctl.common import Invalid, load_toml
from support import ROOT, git, run


EXAMPLE = Path(ROOT, "config", "registry.example.toml")
QUERY = ("--company", "acme", "--application", "notes", "--environment", "test", "--alias", "summary")


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.data = load_toml(EXAMPLE)
        self.rows = self.data["application"]
        self.row = next(row for row in self.rows if row["environment"] == "test")

    def test_scopes_are_independent_even_with_the_same_alias(self):
        for field in ("company", "application", "environment"):
            extra = copy.deepcopy(self.row)
            extra[field] = "other"
            extra["routes"]["summary"]["deployment"] = field
            self.rows.append(extra)
        book = registry.Registry(self.data)
        for row in self.rows:
            key = row["company"], row["application"], row["environment"]
            self.assertEqual(book.resolve(*key, "summary")["deployment"], row["routes"]["summary"]["deployment"])
        for key in (("other", "other", "test"), ("acme", "Notes", "test"), ("acme", "notes", "missing")):
            with self.subTest(key=key), self.assertRaisesRegex(Invalid, "no application registered"):
                book.resolve(*key, "summary")
        for alias in ("draft", "Summary", "missing"):
            with self.subTest(alias=alias), self.assertRaisesRegex(Invalid, "alias not approved"):
                book.resolve("acme", "notes", "live", alias)

    def test_snapshot_is_independent_of_inputs_and_results(self):
        book = registry.Registry(self.data)
        self.row["routes"]["summary"]["deployment"] = "changed"
        book.inventory()[1]["allowed_aliases"].clear()
        book.resolve("acme", "notes", "test", "summary")["deployment"] = "changed"
        self.assertEqual(book.inventory()[1]["allowed_aliases"], ["draft", "summary"])
        self.assertEqual(book.resolve("acme", "notes", "test", "summary")["deployment"], "summary-test")

    def test_rows_and_aliases_have_a_stable_order(self):
        before = registry.Registry(self.data).inventory()
        self.rows.reverse()
        self.row["allowed_aliases"].reverse()
        self.assertEqual(registry.Registry(self.data).inventory(), before)

    def test_invalid_shapes_and_duplicate_scope(self):
        for data, message in ((None, "expected a table"), ({}, "missing setting application"),
                              ({"application": []}, "nonempty array"), ({"application": {}}, "nonempty array"),
                              ({"application": [1]}, "expected a table"), ({"bad\nkey": 1}, "printable ASCII")):
            with self.subTest(data=data), self.assertRaisesRegex(Invalid, message):
                registry.Registry(data)
        self.rows.append(copy.deepcopy(self.row))
        with self.assertRaisesRegex(Invalid, "duplicate company"):
            registry.Registry(self.data)

    def test_all_fields_required_and_no_extra_fields(self):
        for table in (self.data, self.row, self.row["routes"], self.row["routes"]["summary"]):
            table["typo"] = True
            with self.assertRaisesRegex(Invalid, "unknown setting typo"):
                registry.Registry(self.data)
            del table["typo"]
            for field in list(table):
                value = table.pop(field)
                with self.subTest(field=field), self.assertRaisesRegex(Invalid, "missing setting " + field):
                    registry.Registry(self.data)
                table[field] = value

    def test_positive_whole_budgets(self):
        for field in ("requests_per_minute", "tokens_per_minute"):
            for value in (True, False, 0, -1, 1.5, "12", None):
                self.row[field] = value
                with self.subTest(field=field, value=value), self.assertRaisesRegex(Invalid, "positive integer"):
                    registry.Registry(self.data)
            self.row[field] = 1
        registry.Registry(self.data)

    def test_invalid_names_classification_and_routes(self):
        for field, value, message in (
            ("company", "unknown", "company alias"), ("application", "", "application"),
            ("environment", "*", "environment"), ("team", " ops", "team"),
            ("technical_owner", 0, "technical_owner"), ("data_classification", "unspecified", "classification"),
            ("allowed_aliases", "draft", "nonempty array"), ("allowed_aliases", [], "nonempty array"),
            ("allowed_aliases", ["draft", "draft"], "duplicate alias"),
            ("allowed_aliases", [["draft"]], "allowed_aliases"), ("routes", [], "expected a table"),
            ("routes", {"summary": "x", "draft": {}}, "expected a table"),
        ):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(Invalid, message):
                registry.Registry({"application": [{**self.row, field: value}]})
        for field in ("provider", "deployment"):
            row = copy.deepcopy(self.row)
            row["routes"]["summary"][field] = " "
            with self.assertRaisesRegex(Invalid, field):
                registry.Registry({"application": [row]})

    def test_invalid_selectors(self):
        book = registry.Registry(self.data)
        for i in range(4):
            args = ["acme", "notes", "test", "summary"]
            args[i] = None
            with self.subTest(i=i), self.assertRaises(Invalid):
                book.resolve(*args)


class RegistryCliTest(unittest.TestCase):
    def cli(self, *args):
        return run([sys.executable, "-m", "platformctl", "registry", *args], cwd=ROOT)

    def failure(self, message, *args, code=1):
        result = self.cli(*args)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(message, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        if code == 1:
            self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_local_inventory_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            git(folder, "init", "-q")
            Path(folder, ".gitignore").write_bytes(Path(ROOT, ".gitignore").read_bytes())
            result = run(["git", "check-ignore", "-v", "config/registry.local.toml"], cwd=folder)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertRegex(result.stdout, r"^\.gitignore:\d+:config/\*\.local\.toml\tconfig/registry\.local\.toml\n$")

    def test_single_registration(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "one.toml")
            entries = EXAMPLE.read_bytes().split(b"[[application]]")[1:]
            test_entry, = [entry for entry in entries if b'environment = "test"' in entry.splitlines()]
            path.write_bytes(b"[[application]]" + test_entry)
            result = self.cli("list", path)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([row["environment"] for row in json.loads(result.stdout)], ["test"])
            self.failure("no application registered", "resolve", path, *QUERY[:5], "live", *QUERY[6:])

    def test_inventory_and_resolution(self):
        result = self.cli("list", EXAMPLE)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        rows = json.loads(result.stdout)
        self.assertEqual([row["environment"] for row in rows], ["live", "test"])
        self.assertEqual(rows[1]["allowed_aliases"], ["draft", "summary"])
        self.assertNotIn("routes", rows[1])
        self.assertEqual(result.stdout, json.dumps(rows, sort_keys=True) + "\n")
        for row in rows:
            query = list(QUERY)
            query[5] = row["environment"]
            result = self.cli("resolve", EXAMPLE, *query)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            del row["allowed_aliases"]
            expected = dict(row, provider="fixture", alias="summary", deployment="summary-" + row["environment"])
            self.assertEqual(result.stdout, json.dumps(expected, sort_keys=True) + "\n")

    def test_no_partial_output_for_a_bad_unrelated_row(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "local copy.toml")
            path.write_bytes(EXAMPLE.read_bytes())
            self.assertEqual(self.cli("resolve", path, *QUERY).returncode, 0)
            path.write_bytes(path.read_bytes().replace(b"= 24000", b"= 0"))
            self.failure("positive integer", "resolve", path, *QUERY)
            self.failure("positive integer", "list", path)

    def test_read_and_parse_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "registry.toml")
            self.failure("registry.toml': cannot read file", "list", path)
            self.failure("cannot read file", "list", folder)
            for raw in (b"\xff", b"[[", EXAMPLE.read_bytes() + b"\n[application.routes.summary]\n"):
                path.write_bytes(raw)
                self.failure("registry.toml': expected valid UTF-8 TOML", "list", path)

    def test_missing_ambiguous_or_unapproved_selection(self):
        self.failure("alias not approved", "resolve", EXAMPLE, *QUERY[:5], "live", "--alias", "draft")
        self.failure("no application registered", "resolve", EXAMPLE, "--company", "other", *QUERY[2:])
        self.failure("exactly once", "resolve", EXAMPLE, *QUERY, "--company", "other")
        self.failure("--alias exactly once", "resolve", EXAMPLE, *QUERY, "--alias", "draft")
        self.failure("operation", code=2)
        self.failure("--alias", "resolve", EXAMPLE, *QUERY[:-2], code=2)
        self.failure("--alias", "resolve", EXAMPLE, *QUERY[:-2], "--ali", "summary", code=2)
        self.failure("unrecognized arguments", "list", EXAMPLE, "--company", "acme", code=2)
