"""The reader of kustomize's output (tests/rendered.py): it reads the block YAML kustomize writes,
and refuses what it cannot read rather than misread it."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rendered  # noqa: E402

TEXT = """apiVersion: v1
kind: ConfigMap
metadata:
  labels:
    app: x
  name: config-abc1234567
  namespace: ns
data:
  file.ini: |
    [a]
    key = $__file{/x}

    [b]
  kept: |-
    no newline
  plain: some text
    that continues
  quoted: "a: \\"b\\""
  single: 'it''s'
  number: 3000
  ratio: 0.5
  dot: .
  word: "3000"
  flag: true
  empty: {}
  none: []
  nothing:
spec:
  ports:
  - name: http
    port: 3000
  - port: 9100
  args:
  - --one
  - two
  nested:
  - - a
    - b
---
kind: Second
"""


class ReaderTest(unittest.TestCase):
    def test_it_reads_kustomize_block_yaml(self):
        first, second = rendered.documents(TEXT)
        self.assertEqual(second, {"kind": "Second"})
        self.assertEqual(first["metadata"], {"labels": {"app": "x"}, "name": "config-abc1234567", "namespace": "ns"})
        data = first["data"]
        self.assertEqual(data["file.ini"], "[a]\nkey = $__file{/x}\n\n[b]\n")
        self.assertEqual(data["kept"], "no newline")
        self.assertEqual(data["plain"], "some text that continues")
        self.assertEqual(data["quoted"], 'a: "b"')
        self.assertEqual(data["single"], "it's")
        self.assertEqual((data["number"], data["word"], data["flag"]), (3000, "3000", True))
        self.assertEqual((data["ratio"], data["dot"]), (0.5, "."))
        self.assertEqual((data["empty"], data["none"], data["nothing"]), ({}, [], None))
        self.assertEqual(first["spec"]["ports"], [{"name": "http", "port": 3000}, {"port": 9100}])
        self.assertEqual(first["spec"]["args"], ["--one", "two"])
        self.assertEqual(first["spec"]["nested"], [["a", "b"]])

    def test_it_refuses_what_it_cannot_read(self):
        for text in ("a: {b: c}\n", "a: [b]\n", "a: &x b\n", "a: !!str b\n", "a: >\n  b\n", "a: |2\n  b\n",
                     "a: 1\na: 2\n", "a: 1\n b\n c: d\n", "a: \"open\n", "- a\nb: c\n",
                     "a: |+\n  b\n\n", "a: .inf\n", "a: 1e-07\n"):
            with self.subTest(text=text):
                with self.assertRaises(rendered.Unsupported):
                    rendered.parse(text)

    def test_find_takes_the_hash_suffix_and_wants_exactly_one(self):
        docs = rendered.documents(TEXT)
        self.assertIs(rendered.find(docs, "ConfigMap", "config", "ns"), docs[0])
        with self.assertRaises(AssertionError):
            rendered.find(docs, "ConfigMap", "config", "other")
        with self.assertRaises(AssertionError):
            rendered.find(docs + docs, "ConfigMap", "config")


if __name__ == "__main__":
    unittest.main()
