"""The values modules read as ${PLATFORM_...} placeholders, and the ConfigMap Flux substitutes from."""
import json

from .common import Invalid

CONFIGMAP_NAME = "platform-values"
CONFIGMAP_NAMESPACE = "flux-system"

# Every value a module may read, and how it comes from the (validated) settings.
VALUES = {
    "PLATFORM_PROFILE": lambda s: s["profile"],
    "PLATFORM_DOMAIN": lambda s: s["cluster"]["domain"],
    "PLATFORM_MODULES": lambda s: ",".join(s["modules"]["enabled"]),
    "PLATFORM_SLO_AVAILABILITY": lambda s: number(s["slo"]["availability"]),
    "PLATFORM_SLO_LATENCY_SECONDS": lambda s: number(s["slo"]["latency_seconds"]),
    "PLATFORM_SLO_LATENCY": lambda s: number(s["slo"]["latency"]),
    "PLATFORM_LIMITS_USER_REQUESTS": lambda s: str(s["limits"]["user_requests_per_second"]),
    "PLATFORM_LIMITS_USER_BURST": lambda s: str(s["limits"]["user_burst"]),
    "PLATFORM_LIMITS_COMPANY_REQUESTS": lambda s: str(s["limits"]["company_requests_per_second"]),
    "PLATFORM_LIMITS_COMPANY_BURST": lambda s: str(s["limits"]["company_burst"]),
    "PLATFORM_LIMITS_MESSAGE_BYTES": lambda s: str(s["limits"]["message_bytes"]),
    # The shared count's windows are whole minutes: a minute's sustained calls plus one burst.
    "PLATFORM_LIMITS_USER_PER_MINUTE": lambda s: per_minute(s["limits"], "user"),
    "PLATFORM_LIMITS_COMPANY_PER_MINUTE": lambda s: per_minute(s["limits"], "company"),
    "PLATFORM_APPROVAL_MAX_AGE": lambda s: str(s["approval"]["max_age"]),
}


def per_minute(limits, who):
    return str(limits[f"{who}_requests_per_second"] * 60 + limits[f"{who}_burst"])


def number(value):
    """A number the way the metrics store writes a histogram bound in its `le` label (1, 2.5, 0.001),
    so a rule can name that bucket, and PromQL reads it as the same number."""
    return format(float(value), ".15g")


def substitute(text, settings):
    """`text` as Flux renders it from these settings: "$$" becomes one literal "$", and each
    ${...} its platform value. Any other ${...}, or one never closed, is an error, as the lint
    refuses it."""
    out = []
    i = 0
    while i < len(text):
        if text.startswith("$$", i):
            out.append("$")
            i += 2
        elif text.startswith("${", i):
            end = text.find("}", i + 2)
            if end < 0:
                raise Invalid("an unclosed ${")
            name = text[i + 2:end]
            if name not in VALUES:
                raise Invalid(f"${{{name}}} is not a platform value")
            out.append(VALUES[name](settings))
            i = end + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def render(settings):
    """The ConfigMap for validated settings, as YAML text."""
    lines = ["apiVersion: v1", "kind: ConfigMap", "metadata:",
             f"  name: {CONFIGMAP_NAME}", f"  namespace: {CONFIGMAP_NAMESPACE}", "data:"]
    for key, get in VALUES.items():
        # A JSON string is a valid YAML scalar, so every value stays one quoted string.
        lines.append(f"  {key}: {json.dumps(get(settings))}")
    return "\n".join(lines) + "\n"
