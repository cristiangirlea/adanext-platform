"""Prints the static words of Keycloak's routes, for keycloak-route-words.txt: every part of every
@jakarta.ws.rs.Path value in the class files of the jars in a folder that is not a whole template
(`{realm}`, `{path:.*}`). The jars are read as data, never run. Usage:
    python -I route_words.py <folder of Keycloak's org.keycloak.*.jar> <image it came from>
"""
import os
import sys
import zipfile

PATH = "Ljakarta/ws/rs/Path;"


class _Reader:
    def __init__(self, data):
        self.data, self.at = data, 0

    def u(self, n):
        value = int.from_bytes(self.data[self.at:self.at + n], "big")
        self.at += n
        return value


def _element(r, pool, found):
    tag = chr(r.u(1))
    if tag in "BCDFIJSZsc":
        index = r.u(2)
        return pool.get(index) if tag == "s" else None
    if tag == "e":
        r.u(4)
    elif tag == "@":
        _annotation(r, pool, found)
    elif tag == "[":
        for _ in range(r.u(2)):
            _element(r, pool, found)
    return None


def _annotation(r, pool, found):
    kind = pool.get(r.u(2))
    for _ in range(r.u(2)):
        name = pool.get(r.u(2))
        value = _element(r, pool, found)
        if kind == PATH and name == "value" and isinstance(value, str):
            found.add(value)


def _attributes(r, pool, found):
    for _ in range(r.u(2)):
        name, length = pool.get(r.u(2)), r.u(4)
        end = r.at + length
        if name == "RuntimeVisibleAnnotations":
            for _ in range(r.u(2)):
                _annotation(r, pool, found)
        r.at = end


def class_paths(data):
    """The @Path values on a class file's class, fields and methods."""
    found, r = set(), _Reader(data)
    if r.u(4) != 0xCAFEBABE:
        return found
    r.u(4)
    count, pool, k = r.u(2), {}, 1
    while k < count:
        tag = r.u(1)
        if tag == 1:
            n = r.u(2)
            pool[k] = r.data[r.at:r.at + n].decode("utf-8", "replace")
            r.at += n
        elif tag in (7, 8, 16, 19, 20):
            r.u(2)
        elif tag == 15:
            r.u(3)
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            r.u(4)
        elif tag in (5, 6):
            r.u(8)
            k += 1
        else:
            return found
        k += 1
    if PATH not in pool.values():
        return found
    r.u(6)
    interfaces = r.u(2)
    r.at += 2 * interfaces
    for _ in range(2):  # fields, then methods
        for _ in range(r.u(2)):
            r.u(6)
            _attributes(r, pool, found)
    _attributes(r, pool, found)
    return found


def parts(path):
    """A path's parts, split on slashes outside a template's braces."""
    out, depth, part = [], 0, ""
    for c in path:
        depth += (c == "{") - (c == "}")
        if c == "/" and depth == 0:
            out.append(part)
            part = ""
        else:
            part += c
    return [p for p in out + [part] if p]


def is_template(part):
    return part.startswith("{") and part.endswith("}") and part.count("{") == 1


def words(folder):
    paths = set()
    for name in sorted(os.listdir(folder)):
        if name.endswith(".jar"):
            with zipfile.ZipFile(os.path.join(folder, name)) as z:
                for entry in z.namelist():
                    if entry.endswith(".class"):
                        paths |= class_paths(z.read(entry))
    return sorted({p for path in paths for p in parts(path) if not is_template(p)})


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or not os.path.isdir(argv[0]):
        print("usage: route_words.py <folder of Keycloak's org.keycloak.*.jar> <image it came from>", file=sys.stderr)
        return 1
    found = words(argv[0])
    if not found:
        print(f"route_words: no @Path values in the jars in {argv[0]}", file=sys.stderr)
        return 1
    print(f"# The static words of Keycloak's routes, from the @Path values in {argv[1]}")
    print("# (route_words.py). A route label passes the health check only if its parts are these or templates.")
    for w in found:
        print(w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
