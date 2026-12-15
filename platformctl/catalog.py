"""Compile approved server releases into gateway routes or Ada chat settings."""
import json
import re

from .common import Invalid, exact_keys, load_toml

LABEL = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}")
IMAGE = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?"
                   r"(?:/[a-z0-9]+(?:[_.-][a-z0-9]+)*)+(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?@sha256:[0-9a-f]{64}")
FIELDS = ("name", "namespace", "service", "deployment", "container")
RESOURCE_PREFIX = "catalog-"
GATEWAY = "agentgateway.dev/v1alpha1"
NETWORKING = "gateway.networking.k8s.io"


def require(condition, message):
    if not condition:
        raise Invalid("catalog: " + message)


def matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value)


FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def check_contracts(contracts, tools, where):
    require(isinstance(contracts, dict) and set(contracts) == set(tools),
            f"{where} needs one contract per configured tool")
    for tool, spec in contracts.items():
        path = f"{where}.contracts.{tool}"
        require(isinstance(spec, dict), f"{path} must be a table")
        exact_keys(spec, ("description", "unsigned", "booleans", "choices"), path)
        require(isinstance(spec["description"], str) and spec["description"].strip(),
                f"{path} needs the exact approved description")
        require(isinstance(spec["unsigned"], list) and isinstance(spec["booleans"], list)
                and isinstance(spec["choices"], dict), f"{path} has invalid result field types")
        fields = spec["unsigned"] + spec["booleans"] + list(spec["choices"])
        require(fields and all(matches(name, FIELD) for name in fields) and len(fields) == len(set(fields)),
                f"{path} needs distinct result field names")
        for options in spec["choices"].values():
            require(isinstance(options, list) and options
                    and all(isinstance(value, str) and value.strip() for value in options)
                    and len(options) == len(set(options)), f"{path} needs distinct nonempty choices")


def approved(data):
    exact_keys(data, ("servers",), "catalog")
    servers = data["servers"]
    require(isinstance(servers, list) and servers, "expected at least one server")
    names, targets = set(), set()
    for index, item in enumerate(servers):
        where = f"servers[{index}]"
        require(isinstance(item, dict), f"{where} must be a table")
        exact_keys(item, (*FIELDS, "approved", "optional", "tools", "image", "effect", "contracts"), where)
        require(item["effect"] == "read", f"{where} supports only explicitly read-only tools")
        require(item["approved"] is True, f"{where} requires explicit approval")
        require(isinstance(item["optional"], bool), f"{where}.optional must be boolean")
        for field in FIELDS:
            require(matches(item[field], LABEL), f"{where}.{field} must be a DNS label")
        require(len(RESOURCE_PREFIX + item["name"]) <= 63, f"{where} generated name must fit a DNS label")
        require(matches(item["image"], IMAGE), f"{where} needs an image pinned by SHA-256")
        tools = item["tools"]
        require(isinstance(tools, list) and tools and all(matches(t, TOOL) for t in tools)
                and len(tools) == len(set(tools)), f"{where} needs distinct tool names")
        # Ada preserves hyphens and underscores, maps dots to underscores and caps names at 64 bytes.
        aliases = {item["name"] + "__" + t.replace(".", "_") for t in tools}
        require(len(aliases) == len(tools) and all(len(alias) <= 64 for alias in aliases),
                f"{where} has colliding or overlong client tool names")
        check_contracts(item["contracts"], tools, where)
        target = (item["namespace"], item["service"])
        require(item["name"] not in names and target not in targets, "duplicate name or service")
        names.add(item["name"])
        targets.add(target)
    return sorted(servers, key=lambda s: s["name"])


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "duplicate field in the release JSON")
    return fields


def inventory(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f, object_pairs_hook=unique_fields)
    except (OSError, ValueError, RecursionError):
        raise Invalid("catalog: cannot read the release JSON") from None
    require(isinstance(data, dict) and data.get("apiVersion") == "v1" and data.get("kind") == "List"
            and isinstance(data.get("items"), list), "expected a Kubernetes v1 List")
    objects = {}
    for item in data["items"]:
        require(isinstance(item, dict), "invalid inventory object")
        kind = item.get("kind")
        require(isinstance(kind, str), "missing kind")
        require(kind in ("Service", "Deployment"), "inventory supports only Service and Deployment objects")
        meta = item.get("metadata")
        require(isinstance(meta, dict) and isinstance(meta.get("name"), str)
                and isinstance(meta.get("namespace"), str), "missing name or namespace")
        key = (kind, meta["namespace"], meta["name"])
        require(key not in objects, "duplicate inventory resource")
        require(item.get("apiVersion") == ("v1" if kind == "Service" else "apps/v1"),
                "unexpected resource version")
        objects[key] = item["spec"]
    return objects


LABEL_PART = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9_.-]{0,61}[a-zA-Z0-9])?")
# Kubernetes checks the 253-character limit on the complete label prefix.
DNS_PART = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")


def label_key(key):
    if not isinstance(key, str):
        return False
    prefix, slash, name = key.rpartition("/")
    return LABEL_PART.fullmatch(name) and (not slash or (
        len(prefix) <= 253 and all(DNS_PART.fullmatch(part) for part in prefix.split("."))))


def label_value(value):
    return value == "" or matches(value, LABEL_PART)


def valid_labels(labels):
    return isinstance(labels, dict) and all(label_key(k) and label_value(v) for k, v in labels.items())


def check_selector(deploy, where):
    selector = deploy["selector"]
    labels = deploy["template"]["metadata"]["labels"]
    equal = selector.get("matchLabels", {})
    expressions = selector.get("matchExpressions", [])
    message = f"{where} deployment selector must match its pod template"
    require(valid_labels(labels)
            and set(selector) <= {"matchLabels", "matchExpressions"}
            and valid_labels(equal) and isinstance(expressions, list) and (equal or expressions), message)
    require(all(k in labels and labels[k] == v for k, v in equal.items()), message)
    for expr in expressions:
        key, op = expr["key"], expr["operator"]
        values = expr.get("values", [])
        require(label_key(key) and isinstance(values, list)
                and all(label_value(v) for v in values)
                and set(expr) <= {"key", "operator", "values"}, message)
        if op in ("In", "NotIn"):
            require(values and ((labels.get(key) in values) == (op == "In")), message)
        else:
            require(op in ("Exists", "DoesNotExist") and not values
                    and ((key in labels) == (op == "Exists")), message)


def check_target(pod, target, where):
    message = f"{where} needs a valid TCP targetPort"
    if type(target) is int:
        require(1 <= target <= 65535, message)
        return
    require(isinstance(target, str) and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", target)
            and len(target) <= 15 and re.search("[a-z]", target), message)
    # Native sidecars can also expose named ports. Ordinary init containers exit.
    containers = list(pod["containers"])
    containers.extend(c for c in pod.get("initContainers", []) if c.get("restartPolicy") == "Always")
    ports = [p for c in containers for p in c.get("ports", []) if p.get("name") == target]
    require(len(ports) == 1 and ports[0].get("protocol", "TCP") == "TCP"
            and type(ports[0].get("containerPort")) is int
            and 1 <= ports[0]["containerPort"] <= 65535, message)


def verify(server, objects):
    ns = server["namespace"]
    where = server["name"]
    svc = objects["Service", ns, server["service"]]
    require(svc.get("type", "ClusterIP") == "ClusterIP", f"{where} requires a ClusterIP service")
    ports = [p for p in svc["ports"] if p["name"] == "mcp"]
    require(len(ports) == 1 and ports[0].get("protocol", "TCP") == "TCP",
            f"{where} requires one named mcp TCP port")
    port = ports[0]["port"]
    require(type(port) is int and 1 <= port <= 65535, f"{where} has invalid port")
    selector = svc["selector"]
    require(selector and valid_labels(selector),
            f"{where} needs a nonempty service selector")
    selected = []
    for (kind, namespace, name), spec in objects.items():
        if kind == "Deployment" and namespace == ns:
            labels = spec["template"]["metadata"]["labels"]
            if all(labels.get(k) == v for k, v in selector.items()):
                selected.append(name)
    require(selected == [server["deployment"]], f"{where} must select only the declared deployment")
    deploy = objects["Deployment", ns, selected[0]]
    check_selector(deploy, where)
    pod = deploy["template"]["spec"]
    check_target(pod, ports[0].get("targetPort", port), where)
    images = [c["image"] for c in pod["containers"] if c["name"] == server["container"]]
    require(images == [server["image"]], f"{where} container differs from the approved digest")
    return port


def resources(server, domain, port):
    name = server["name"]
    path = "/mcp/" + name
    url = f"https://mcp.{domain}{path}"
    host = f'{server["service"]}.{server["namespace"]}.svc.cluster.local'
    meta = {"name": RESOURCE_PREFIX + name, "namespace": "agentgateway-system",
            "annotations": {"adanext.io/approved-image": server["image"]}}
    static = {"host": host, "port": port, "path": "/mcp", "protocol": "StreamableHTTP",
              "policies": {"tls": {"mtlsCertificateRef": [{"name": "agentgateway-backend-client"}]}}}
    backend = {"apiVersion": GATEWAY, "kind": "AgentgatewayBackend", "metadata": meta,
               "spec": {"mcp": {"targets": [{"name": name, "static": static}]}}}
    paths = [path, "/.well-known/oauth-protected-resource" + path]
    rule = {"matches": [{"path": {"type": "Exact", "value": p}} for p in paths],
            "backendRefs": [{"group": "agentgateway.dev", "kind": backend["kind"], "name": meta["name"]}]}
    route = {"apiVersion": NETWORKING + "/v1", "kind": "HTTPRoute", "metadata": meta,
             "spec": {"parentRefs": [{"name": "agentgateway-proxy"}], "rules": [rule]}}
    remote = {"backendRef": {"name": "keycloak", "kind": "Service", "namespace": "keycloak", "port": 8080},
              "jwksPath": "/realms/mcp/protocol/openid-connect/certs"}
    provider = {"issuer": f"https://auth.{domain}/realms/mcp", "audiences": [url], "jwks": {"remote": remote}}
    metadata = {"resource": url, "scopesSupported": ["openid", "mcp"], "bearerMethodsSupported": ["header"]}
    jwt = {"mode": "Strict", "providers": [provider], "mcp": {"resourceMetadata": metadata}}
    target = {"group": NETWORKING, "kind": "HTTPRoute", "name": meta["name"]}
    policy = {"apiVersion": GATEWAY, "kind": "AgentgatewayPolicy", "metadata": meta,
              "spec": {"targetRefs": [target], "traffic": {"jwtAuthentication": jwt}}}
    client = {"name": name, "url": url, "tools": sorted(server["tools"]), "optional": server["optional"],
              "effect": "read", "contracts": server["contracts"]}
    return (backend, route, policy), client


def render(path, release, domain, output):
    try:
        servers = approved(load_toml(path))
        objects = inventory(release)
        items, clients = [], []
        for server in servers:
            generated, client = resources(server, domain, verify(server, objects))
            items.extend(generated)
            clients.append(client)
    except (KeyError, AttributeError, TypeError, OSError, UnicodeError, RecursionError):
        raise Invalid("catalog: incomplete or malformed release or catalog") from None
    result = {"mcp_servers": clients} if output == "ada" else {"apiVersion": "v1", "kind": "List", "items": items}
    return json.dumps(result, indent=2, sort_keys=True) + "\n"
