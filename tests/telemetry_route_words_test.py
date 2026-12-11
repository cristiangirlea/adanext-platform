"""route_words.py: it reads the @Path values of class files in jars (on the class, a field and a
method; past an interface, a long constant and other annotations), keeps the static parts that are
not whole templates, and refuses a missing folder or jars without routes."""
import importlib.util
import io
import os
import struct
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "route_words", os.path.join(ROOT, "modules", "telemetry", "tests", "route_words.py"))
words = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(words)


def utf8(text):
    data = text.encode()
    return b"\x01" + struct.pack(">H", len(data)) + data


def annotations(*entries):
    """A RuntimeVisibleAnnotations body: (type index, [(name index, tag, value index)])."""
    body = struct.pack(">H", len(entries))
    for kind, pairs in entries:
        body += struct.pack(">HH", kind, len(pairs))
        for name, tag, value in pairs:
            body += struct.pack(">H", name) + tag.encode() + struct.pack(">H", value)
    return body


def class_file(class_path, field_path, method_path):
    pool = [
        utf8("Ljakarta/ws/rs/Path;"),  # 1
        utf8("value"),  # 2
        utf8(class_path),  # 3
        utf8("RuntimeVisibleAnnotations"),  # 4
        utf8("T"),  # 5
        b"\x07" + struct.pack(">H", 5),  # 6: class T
        utf8("java/lang/Object"),  # 7
        b"\x07" + struct.pack(">H", 7),  # 8: class Object
        utf8("m"),  # 9
        utf8("()V"),  # 10
        utf8(method_path),  # 11
        b"\x05" + struct.pack(">q", 7),  # 12 (and 13): a long takes two entries
        utf8("Ljakarta/ws/rs/Produces;"),  # 14
        utf8("text/plain"),  # 15
        utf8("f"),  # 16
        utf8(field_path),  # 17
        utf8("Ljava/lang/Runnable;"),  # 18
        b"\x07" + struct.pack(">H", 18),  # 19: an interface
    ]
    count = 1 + len(pool) + 1
    out = b"\xca\xfe\xba\xbe" + struct.pack(">HHH", 0, 61, count) + b"".join(pool)
    out += struct.pack(">HHH", 0x21, 6, 8)
    out += struct.pack(">HH", 1, 19)  # one interface
    attr = lambda body: struct.pack(">HI", 4, len(body)) + body
    out += struct.pack(">H", 1) + struct.pack(">HHHH", 1, 16, 5, 1) + attr(annotations((1, [(2, "s", 17)])))
    method = annotations((14, [(2, "s", 15)]), (1, [(2, "s", 11)]))
    out += struct.pack(">H", 1) + struct.pack(">HHHH", 1, 9, 10, 1) + attr(method)
    out += struct.pack(">H", 1) + attr(annotations((1, [(2, "s", 3)])))
    return out


class RouteWordsTest(unittest.TestCase):
    def folder(self, entries):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = tmp.name
        with zipfile.ZipFile(os.path.join(d, "org.keycloak.example.jar"), "w") as z:
            for name, data in entries.items():
                z.writestr(name, data)
        return d

    def test_it_reads_the_paths_on_a_class_a_field_and_a_method(self):
        data = class_file("/realms/{realm}/accounts", "linked/{id: [0-9]+}", "{path:.*}/index.{html:html}")
        self.assertEqual(words.class_paths(data),
                         {"/realms/{realm}/accounts", "linked/{id: [0-9]+}", "{path:.*}/index.{html:html}"})

    def test_it_keeps_the_static_parts_only(self):
        d = self.folder({"a/T.class": class_file("/realms/{realm}/accounts", "linked/{id: [0-9]+}",
                                                 "{path:.*}/index.{html:html}"),
                         "a/readme.txt": b"not a class", "a/Broken.class": b"\xca\xfe\xba\xbe\x00"})
        self.assertEqual(words.words(d), ["accounts", "index.{html:html}", "linked", "realms"])

    def test_a_template_s_slash_does_not_split_it(self):
        self.assertEqual(words.parts("/a/{p: [a-z]+/x}/b//c"), ["a", "{p: [a-z]+/x}", "b", "c"])
        self.assertTrue(words.is_template("{version : v\\d[0-9a-zA-Z_\\-]*}"))
        self.assertFalse(words.is_template("index.{html:html}"))
        self.assertFalse(words.is_template("{a}{b}"))

    def test_it_writes_the_word_file_with_its_image(self):
        d = self.folder({"a/T.class": class_file("/realms/{realm}", "x", "y")})
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(words.main([d, "example.invalid/keycloak:1.2.3"]), 0)
        lines = out.getvalue().split("\n")
        self.assertEqual(lines[0], "# The static words of Keycloak's routes, from the @Path values in "
                                   "example.invalid/keycloak:1.2.3")
        self.assertEqual([l for l in lines if l and not l.startswith("#")], ["realms", "x", "y"])

    def test_a_missing_folder_or_jars_without_routes_fail(self):
        empty = self.folder({"a/readme.txt": b"nothing"})
        for argv, message in (([], "usage: route_words.py"), ([os.path.join(empty, "none"), "img"], "usage:"),
                              ([empty, "img"], "no @Path values in the jars in")):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(words.main(argv), 1)
                self.assertIn(message, err.getvalue())
                self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
