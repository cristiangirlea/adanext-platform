"""Read `kubectl kustomize` output into Python objects, with the standard library only.

kustomize writes block YAML: two-space mappings, sequences at their key's indent, quoted or plain
scalars, and `|` block scalars. This reads exactly that and refuses anything else (flow style,
anchors, tags), so a test never checks a document it misread.
"""
import json
import re
import subprocess

_PLAIN_INT = re.compile(r"-?(0|[1-9][0-9]*)")
_PLAIN_FLOAT = re.compile(r"[-+]?(?:[0-9][0-9_]*\.[0-9_]*|\.[0-9][0-9_]*)(?:[eE][-+][0-9]+)?")


class Unsupported(ValueError):
    pass


def render(path):
    """The documents `kubectl kustomize path` renders, as objects."""
    r = subprocess.run(["kubectl", "kustomize", path], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise AssertionError(f"kubectl kustomize {path}: {r.stderr}")
    return documents(r.stdout)


def documents(text):
    return [parse(d) for d in re.split(r"(?m)^---\n", text) if d.strip()]


def parse(text):
    lines = [l for l in text.split("\n")]
    value, i = _node(lines, _skip(lines, 0), 0)
    if _skip(lines, i) < len(lines):
        raise Unsupported(f"line {i + 1}: unexpected {lines[i]!r}")
    return value


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _skip(lines, i):
    while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith("#")):
        i += 1
    return i


def _node(lines, i, indent):
    if i < len(lines) and lines[i][indent:].startswith("-") and lines[i][indent:indent + 2] in ("- ", "-"):
        return _sequence(lines, i, indent)
    return _mapping(lines, i, indent)


def _sequence(lines, i, indent):
    out = []
    while i < len(lines) and _indent(lines[i]) == indent and lines[i][indent:indent + 1] == "-":
        rest = lines[i][indent + 1:]
        if not rest.strip():
            i = _skip(lines, i + 1)
            value, i = _node(lines, i, _indent(lines[i]))
        elif rest[1:3] == "- " or rest[1:] == "-":
            # A sequence that starts on the dash line.
            child = indent + 2
            lines = lines[:i] + [" " * child + rest[1:]] + lines[i + 1:]
            value, i = _sequence(lines, i, child)
        elif _key(rest.strip()) is not None:
            # A mapping that starts on the dash line: read it with the dash as indentation.
            child = indent + 2
            lines = lines[:i] + [" " * child + rest[1:]] + lines[i + 1:]
            value, i = _mapping(lines, i, child)
        else:
            value, i = _scalar(rest.strip(), lines, i, indent)
        out.append(value)
        i = _skip(lines, i)
    return out, i


def _key(text):
    m = re.match(r'^("(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\'|[^\s:#][^:#]*?):(?: |$)', text)
    return m


def _mapping(lines, i, indent):
    out = {}
    while i < len(lines) and _indent(lines[i]) == indent and not lines[i][indent:].startswith("- "):
        text = lines[i][indent:]
        m = _key(text)
        if m is None:
            raise Unsupported(f"line {i + 1}: not a mapping entry: {text!r}")
        key = _unquote(m.group(1))
        if key in out:
            raise Unsupported(f"line {i + 1}: duplicate key {key!r}")
        rest = text[m.end():].strip()
        if rest:
            value, i = _scalar(rest, lines, i, indent)
        else:
            j = _skip(lines, i + 1)
            if j < len(lines) and _indent(lines[j]) > indent:
                value, i = _node(lines, j, _indent(lines[j]))
            elif j < len(lines) and _indent(lines[j]) == indent and lines[j][indent:indent + 2] in ("- ", "-"):
                value, i = _sequence(lines, j, indent)
            else:
                value, i = None, j
        out[key] = value
        i = _skip(lines, i)
    return out, i


def _unquote(text):
    if text.startswith('"'):
        return json.loads(text)
    if text.startswith("'"):
        return text[1:-1].replace("''", "'")
    return text


def _scalar(text, lines, i, indent):
    if text in ("|", "|-"):
        block, j = [], i + 1
        while j < len(lines) and (not lines[j].strip() or _indent(lines[j]) > indent):
            block.append(lines[j])
            j += 1
        while block and not block[-1].strip():
            block.pop()
        width = min((_indent(l) for l in block if l.strip()), default=0)
        body = "\n".join(l[width:] for l in block)
        return body + ("" if text == "|-" else "\n"), j
    if text[0] in "[{&*!>|%@`" and text not in ("{}", "[]"):
        raise Unsupported(f"line {i + 1}: flow style, an anchor, a tag, or a folded or kept (|+) block: {text!r}")
    if text == "{}":
        return {}, i + 1
    if text == "[]":
        return [], i + 1
    # A scalar continues on the lines indented deeper than its key or dash, joined by spaces.
    j = i + 1
    while j < len(lines) and lines[j].strip() and _indent(lines[j]) > indent:
        more = lines[j].strip()
        if _key(more) is not None or more.startswith("- ") or more == "-":
            raise Unsupported(f"line {j + 1}: a key or an item inside a scalar: {more!r}")
        text += " " + more
        j += 1
    if text[0] in "\"'":
        if text[0] == '"' and not re.fullmatch(r'"(?:[^"\\]|\\.)*"', text) or \
                text[0] == "'" and not re.fullmatch(r"'(?:[^']|'')*'", text):
            raise Unsupported(f"line {i + 1}: a quoted scalar this reader cannot read: {text[:40]!r}")
        return _unquote(text), j
    if " #" in text:
        text = text.split(" #", 1)[0].rstrip()
    if text in ("true", "false"):
        return text == "true", j
    if text in ("null", "~"):
        return None, j
    if _PLAIN_INT.fullmatch(text):
        return int(text), j
    if _PLAIN_FLOAT.fullmatch(text):
        return float(text), j
    if text.lower() in (".inf", "-.inf", "+.inf", ".nan") or re.fullmatch(r"[-+]?[0-9]+[eE][-+]?[0-9]+", text):
        # A special float, or an exponent without a point, which YAML versions read differently.
        raise Unsupported(f"line {i + 1}: a number this reader does not read: {text!r}")
    return text, j


def find(docs, kind, name, namespace=None):
    """The one document of `kind` named `name` (or `name` with kustomize's hash suffix)."""
    found = [d for d in docs if d.get("kind") == kind
             and re.fullmatch(rf"{re.escape(name)}(-[a-z0-9]{{10}})?", d["metadata"]["name"])
             and (namespace is None or d["metadata"].get("namespace") == namespace)]
    if len(found) != 1:
        raise AssertionError(f"{kind} {name}: {len(found)} found")
    return found[0]
