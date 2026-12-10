"""The Flux objects that install the enabled modules: one GitRepository at the pinned ref, and one
Kustomization per module, ordered by its needs."""
import json

from . import contract
from .common import Invalid
from .values import CONFIGMAP_NAME, CONFIGMAP_NAMESPACE

SOURCE_NAME = "platform"
PREFIX = "platform-"


def order(modules_dir, enabled):
    """The enabled modules, each after everything it needs; ties in name order, so the output is
    the same on every run."""
    needs = {m: set(contract.load(modules_dir, m)["needs"]) for m in enabled}
    done, out = set(), []
    while len(out) < len(enabled):
        ready = sorted(m for m in enabled if m not in done and needs[m] <= done)
        if not ready:
            left = ", ".join(sorted(set(enabled) - done))
            raise Invalid(f"modules {left} need each other in a cycle")
        done.add(ready[0])
        out.append(ready[0])
    return out, needs


def ref_field(ref):
    """Flux's ref for a validated settings ref: a full commit hash, otherwise a tag."""
    return ("commit" if len(ref) == 40 and all(c in "0123456789abcdef" for c in ref) else "tag"), ref


def render(settings, modules_dir):
    """The Flux objects for validated settings, as YAML text."""
    q = json.dumps
    kind, ref = ref_field(settings["source"]["ref"])
    docs = [[
        "apiVersion: source.toolkit.fluxcd.io/v1",
        "kind: GitRepository",
        "metadata:",
        f"  name: {SOURCE_NAME}",
        f"  namespace: {CONFIGMAP_NAMESPACE}",
        "spec:",
        "  interval: 10m",
        f"  url: {q(settings['source']['url'])}",
        "  ref:",
        f"    {kind}: {q(ref)}",
    ]]
    modules, needs = order(modules_dir, settings["modules"]["enabled"])
    for m in modules:
        path = f"./modules/{m}/profiles/{settings['profile']}"
        doc = [
            "apiVersion: kustomize.toolkit.fluxcd.io/v1",
            "kind: Kustomization",
            "metadata:",
            f"  name: {PREFIX}{m}",
            f"  namespace: {CONFIGMAP_NAMESPACE}",
            "spec:",
            "  interval: 10m",
            "  retryInterval: 2m",
            "  timeout: 10m",
            f"  path: {q(path)}",
            "  prune: true",
            # Ready only when everything it applied is ready (a HelmRelease that installs CRDs
            # included), so the modules that need it start after that.
            "  wait: true",
            "  sourceRef:",
            "    kind: GitRepository",
            f"    name: {SOURCE_NAME}",
        ]
        if needs[m]:
            doc.append("  dependsOn:")
            doc += [f"    - name: {PREFIX}{n}" for n in sorted(needs[m])]
        doc += [
            "  postBuild:",
            "    substituteFrom:",
            "      - kind: ConfigMap",
            f"        name: {CONFIGMAP_NAME}",
        ]
        docs.append(doc)
    return "---\n".join("\n".join(d) + "\n" for d in docs)
