"""The module contract (docs/modules.md): loading a module's spec and checking every module."""
import os
import re

from .common import PROFILES, Invalid, exact_keys, load_toml
from .values import VALUES

# Also a valid Kubernetes name once prefixed (platform-<name>): no dash at the end.
NAME = re.compile(r"[a-z]([a-z0-9-]{0,39}[a-z0-9])?")
PLATFORM_VALUE = re.compile(r"PLATFORM_[A-Z0-9_]+")
SPEC_KEYS = ("name", "description", "needs", "provides", "values", "profiles")
# The folders Flux applies; README.md, module.toml, tests/ (acceptance checks) and admin/ (tools an
# administrator runs against a live module) are never substituted. Nothing else may sit in a module. What a profile pulls in from elsewhere is checked on the build instead
# (rendered_problems, run by make render).
APPLIED = ("base", "profiles")
ALLOWED_TOP = {"module.toml", "README.md", "tests", "admin", *APPLIED}


def substitutions(text):
    """Every ${...} Flux would substitute in text, read the way Flux's scanner reads it.

    "$$" is Flux's escape: it becomes one literal "$" and scanning goes on right after it, so in
    "$${a-${B}}" the inner ${B} is still substituted. Yields the text between the braces, or None
    for a "${" that is never closed (Flux refuses those)."""
    i = 0
    while i < len(text):
        if text.startswith("$$", i):
            i += 2
        elif text.startswith("${", i):
            end = text.find("}", i + 2)
            if end < 0:
                yield None
                return
            yield text[i + 2:end]
            i = end + 1
        else:
            i += 1


def substitution_problem(inner, declared):
    """Why one substitution may not reach Flux, or None when it is a declared platform value."""
    if inner is None:
        return "an unclosed ${ (Flux refuses it)"
    if not PLATFORM_VALUE.fullmatch(inner):
        return f"${{{inner}}}, which Flux would replace; write $${{{inner}}} for a literal one"
    if inner not in VALUES:
        return f"${{{inner}}}, which the settings do not provide"
    if inner not in declared:
        return f"${{{inner}}}, which module.toml does not list in values"
    return None


def module_names(modules_dir):
    if not os.path.isdir(modules_dir):
        return []
    return sorted(n for n in os.listdir(modules_dir) if os.path.isdir(os.path.join(modules_dir, n)))


def load(modules_dir, name):
    """A module's module.toml, checked for shape; raises Invalid."""
    path = os.path.join(modules_dir, name, "module.toml")
    spec = load_toml(path)
    exact_keys(spec, SPEC_KEYS, path)
    if spec["name"] != name:
        raise Invalid(f"{path}: name is {spec['name']!r}, but the folder is {name!r}")
    if not isinstance(spec["description"], str) or not spec["description"].strip():
        raise Invalid(f"{path}: description must be a sentence")
    for key in ("needs", "provides", "values", "profiles"):
        if not isinstance(spec[key], list) or not all(isinstance(v, str) for v in spec[key]):
            raise Invalid(f"{path}: {key} must be a list of strings")
    return spec


def lint(modules_dir, required=False):
    """Every problem in every module; an empty list when all hold the contract.

    With required, a modules folder that does not exist is a problem: a check pointed at the wrong
    place must fail, not report that nothing is wrong."""
    if required and not os.path.isdir(modules_dir):
        return [f"{modules_dir}: not a folder"]
    problems = []
    names = module_names(modules_dir)
    for name in names:
        problems += _lint_one(modules_dir, name, names)
    problems += _cycles(modules_dir, names)
    return problems


def _lint_one(modules_dir, name, names):
    out = []
    where = os.path.join(modules_dir, name)
    if not NAME.fullmatch(name):
        out.append(f"{where}: a module name is lowercase letters, digits and dashes, starts with a letter and does not end with a dash")
    try:
        spec = load(modules_dir, name)
    except Invalid as e:
        return out + [str(e)]
    for entry in sorted(set(os.listdir(where)) - ALLOWED_TOP):
        out.append(f"{where}: {entry} is not part of a module (allowed: "
                   f"{', '.join(sorted(ALLOWED_TOP))})")
    # Every module runs locally; a cloud profile comes once it can be tested on a managed cluster.
    if "local" not in spec["profiles"]:
        out.append(f"{where}: every module has a local profile")
    profiles_dir = os.path.join(where, "profiles")
    if os.path.exists(profiles_dir) and not os.path.isdir(profiles_dir):
        out.append(f"{where}: profiles must be a folder")
    for p in spec["profiles"]:
        if p not in PROFILES:
            out.append(f"{where}: unknown profile {p!r} (profiles are {', '.join(PROFILES)})")
        elif not os.path.isfile(os.path.join(profiles_dir, p, "kustomization.yaml")):
            out.append(f"{where}: profiles/{p}/kustomization.yaml is missing")
    for p in sorted(os.listdir(profiles_dir)) if os.path.isdir(profiles_dir) else []:
        if p not in spec["profiles"]:
            out.append(f"{where}: profiles/{p} exists but module.toml does not list it")
    for n in spec["needs"]:
        if n == name:
            out.append(f"{where}: a module cannot need itself")
        elif n not in names:
            out.append(f"{where}: needs {n}, which is not a module")
    for v in spec["values"]:
        if v not in VALUES:
            out.append(f"{where}: values lists {v}, which the settings do not provide")
    used, found = _substitutions(where, spec["values"])
    out += found
    for v in sorted(set(spec["values"]) - used):
        out.append(f"{where}: lists {v} in values but no manifest uses it")
    if not os.path.isfile(os.path.join(where, "README.md")):
        out.append(f"{where}: README.md is missing")
    return out


def _substitutions(module_dir, declared):
    """The platform values every applied file uses, and a problem for each substitution that may not
    reach Flux."""
    used, out = set(), []
    for top in APPLIED:
        for dirpath, _, files in os.walk(os.path.join(module_dir, top)):
            for f in sorted(files):
                file_path = os.path.join(dirpath, f)
                with open(file_path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                for inner in substitutions(text):
                    problem = substitution_problem(inner, declared)
                    if problem:
                        out.append(f"{file_path}: {problem}")
                    else:
                        used.add(inner)
    return used, out


def rendered_problems(text, declared, where):
    """Problems in a profile's kustomize build, which is exactly what Flux substitutes: files a
    profile pulls in from outside its module included."""
    found = (substitution_problem(inner, declared) for inner in substitutions(text))
    return sorted({f"{where}: the build holds {p}" for p in found if p})


def _cycles(modules_dir, names):
    graph = {}
    for n in names:
        try:
            graph[n] = [m for m in load(modules_dir, n)["needs"] if m in names and m != n]
        except Invalid:
            graph[n] = []  # its own problem is already reported
    state, out = {}, []

    def visit(n, path):
        if state.get(n) == "done":
            return
        if state.get(n) == "open":
            out.append(f"{modules_dir}: modules need each other in a cycle: {' -> '.join(path + [n])}")
            return
        state[n] = "open"
        for m in graph[n]:
            visit(m, path + [n])
        state[n] = "done"

    for n in names:
        visit(n, [])
    return out
