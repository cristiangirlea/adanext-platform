"""Project a trusted, dedicated OTLP JSON export into per-company MCP audit batches."""
import base64
from dataclasses import dataclass
import hashlib
import json
import math
import re


MAX_BYTES = 4 * 1024 * 1024
MAX_CALLS = 2048
LABEL = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}")
SUBJECT = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
HOST = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
ISSUER = re.compile(rf"https://({HOST}(?:\.{HOST})*)(?::([1-9][0-9]{{0,4}}))?(?:/[A-Za-z0-9._~-]+)*/?")


class Invalid(ValueError):
    """The entire export must be set aside. Never echo the input in diagnostics."""


@dataclass(frozen=True)
class Batch:
    company: str
    data: bytes
    receipt: str


def access_log(port):
    """Standalone gateway policy for a dedicated collector in the same network namespace."""
    if type(port) is not int or not 1024 <= port <= 65535:
        raise Invalid("choose a collector port from 1024 to 65535")
    remove = ["jwt.sub", "agentgateway.user", "mcp.session.id", "url.query",
              "mcp.resource.uri", "mcp.error.message", "error"]
    return {
        "preset": "otel",
        "remove": remove,
        "otlp": {
            "host": f"127.0.0.1:{port}", "protocol": "grpc",
            "filter": 'mcp.methodName == "tools/call"',
            # OTLP fields replace the console customization, so repeat every removal.
            "fields": {"remove": list(remove), "add": {
                "audit.issuer": "jwt.iss", "audit.company": "jwt.company", "audit.user": "jwt.sub",
                "audit.outcome": ('has(mcp.tool.result) ? (coalesce(mcp.tool.result.isError, false) '
                                  '? "tool_error" : "success") : "unknown"'),
            }},
        },
    }


def require(condition):
    if not condition:
        raise Invalid("expected a complete, attributed MCP tool call export")


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def items(obj, key):
    require(isinstance(obj, dict))
    value = obj.get(key)
    require(isinstance(value, list) and value)
    return value


def text(value, pattern):
    require(isinstance(value, str) and pattern.fullmatch(value))
    return value


def field(attrs, name, kind="stringValue"):
    value = attrs.get(name)
    require(isinstance(value, dict) and set(value) == {kind} and isinstance(value[kind], str))
    return value[kind]


def integer(attrs, name):
    value = field(attrs, name, "intValue")
    require(re.fullmatch(r"-?(0|[1-9][0-9]{0,9})", value))
    return int(value)


def validate_value(value, depth):
    """Check all OTLP attribute values, including those omitted from the batch."""
    require(isinstance(value, dict) and len(value) == 1)
    kind, item = next(iter(value.items()))
    if kind == "stringValue":
        require(isinstance(item, str))
    elif kind == "boolValue":
        require(type(item) is bool)
    elif kind == "intValue":
        require(isinstance(item, str) and re.fullmatch(r"-?(0|[1-9][0-9]{0,18})", item)
                and -(2**63) <= int(item) < 2**63)
    elif kind == "doubleValue":
        require(type(item) in (float, int))
        try:
            require(math.isfinite(item))
        except OverflowError:
            raise Invalid("expected a finite number") from None
    elif kind == "bytesValue":
        require(isinstance(item, str))
        try:
            base64.b64decode(item, validate=True)
        except ValueError:
            raise Invalid("expected a base64 attribute") from None
    else:
        require(depth < 16)
        require(kind in ("arrayValue", "kvlistValue") and isinstance(item, dict) and set(item) <= {"values"})
        values = item.get("values", [])
        require(isinstance(values, list))
        if kind == "kvlistValue":
            attributes(values, depth + 1)
        else:
            for child in values:
                validate_value(child, depth + 1)


def attributes(pairs, depth=0):
    require(isinstance(pairs, list))
    attrs = {}
    for pair in pairs:
        require(isinstance(pair, dict))
        key = pair.get("key")
        require(isinstance(key, str) and key and key not in attrs and "value" in pair)
        validate_value(pair["value"], depth)
        attrs[key] = pair["value"]
    return attrs


def complete_attributes(obj):
    require(isinstance(obj, dict))
    dropped = obj.get("droppedAttributesCount", 0)
    require(type(dropped) is int and dropped == 0)
    return attributes(obj.get("attributes", []))


def project(record, issuer, companies):
    attrs = complete_attributes(record)
    require(field(attrs, "mcp.method.name") == "tools/call")
    require(field(attrs, "audit.issuer") == issuer)
    company = field(attrs, "audit.company")
    require(company in companies)
    timestamp = record.get("timeUnixNano")
    require(isinstance(timestamp, str) and re.fullmatch(r"[1-9][0-9]{0,19}", timestamp)
            and int(timestamp) < 2**64)
    status = integer(attrs, "http.response.status_code")
    require(100 <= status <= 599)
    outcome = field(attrs, "audit.outcome")
    require(outcome in ("success", "tool_error", "unknown"))
    protocol_error = "mcp.error.code" in attrs
    if protocol_error:
        integer(attrs, "mcp.error.code")
    if status >= 400:
        outcome = "gateway_error"
    elif protocol_error:
        outcome = "protocol_error"
    elif not 200 <= status < 300:
        outcome = "unknown"
    return company, {
        "time_unix_nano": timestamp,
        "subject": text(field(attrs, "audit.user"), SUBJECT),
        "target": text(field(attrs, "mcp.target"), LABEL),
        "tool": text(field(attrs, "gen_ai.tool.name"), TOOL),
        "http_status": status, "outcome": outcome,
    }


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(data, company, issuer):
    scope = encode(["mcp-audit-v1", company, issuer])
    return hashlib.sha256(scope + b"\n" + data).hexdigest()


def verify(data, *, company, issuer, receipt):
    """Compare exact bytes and scope with a receipt held separately by the operator."""
    return (isinstance(data, bytes) and isinstance(company, str) and isinstance(issuer, str)
            and isinstance(receipt, str) and digest(data, company, issuer) == receipt)


def prepare(raw, *, issuer, companies):
    """Validate all calls first. Return one batch per company in the export."""
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_BYTES)
    require(isinstance(issuer, str) and len(issuer) <= 512)
    match = ISSUER.fullmatch(issuer)
    require(match and len(match[1]) <= 253 and (not match[2] or int(match[2]) <= 65535))
    require(isinstance(companies, (set, frozenset)) and companies and "unknown" not in companies)
    for name in companies:
        text(name, LABEL)
    try:
        export = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)
    except (ValueError, RecursionError, OverflowError):
        raise Invalid("expected a valid UTF-8 OTLP JSON export") from None
    groups = {}
    count = 0
    for resource in items(export, "resourceLogs"):
        require(isinstance(resource, dict))
        complete_attributes(resource.get("resource", {}))
        for scope in items(resource, "scopeLogs"):
            require(isinstance(scope, dict))
            complete_attributes(scope.get("scope", {}))
            for record in items(scope, "logRecords"):
                count += 1
                require(count <= MAX_CALLS)
                company, event = project(record, issuer, companies)
                groups.setdefault(company, []).append(event)
    batches = []
    for company, events in sorted(groups.items()):
        data = encode({"version": 1, "issuer": issuer, "company": company, "calls": events}) + b"\n"
        batches.append(Batch(company, data, digest(data, company, issuer)))
    return tuple(batches)


def reject_constant(_):
    raise Invalid("expected finite JSON numbers")
