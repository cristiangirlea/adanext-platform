"""The values modules read as ${PLATFORM_...} placeholders, and the ConfigMap Flux substitutes from."""
import json

CONFIGMAP_NAME = "platform-values"
CONFIGMAP_NAMESPACE = "flux-system"

# Every value a module may read, and how it comes from the (validated) settings.
VALUES = {
    "PLATFORM_PROFILE": lambda s: s["profile"],
    "PLATFORM_DOMAIN": lambda s: s["cluster"]["domain"],
    "PLATFORM_MODULES": lambda s: ",".join(s["modules"]["enabled"]),
}


def render(settings):
    """The ConfigMap for validated settings, as YAML text."""
    lines = ["apiVersion: v1", "kind: ConfigMap", "metadata:",
             f"  name: {CONFIGMAP_NAME}", f"  namespace: {CONFIGMAP_NAMESPACE}", "data:"]
    for key, get in VALUES.items():
        # A JSON string is a valid YAML scalar, so every value stays one quoted string.
        lines.append(f"  {key}: {json.dumps(get(settings))}")
    return "\n".join(lines) + "\n"
