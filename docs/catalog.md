# Compile a read-only server catalog

An operator reviews a server release and commits the approved digest, tool list and resource name to a catalog. Run the compiler as part of release preparation with Python 3.11 or later. It reads local files only. The example uses a fictitious release and a reserved domain.

```sh
python -m platformctl catalog config/catalog.example.toml --inventory tests/fixtures/catalog-release.json --settings config/platform.example.toml --out .data/routes.json
python -m platformctl catalog config/catalog.example.toml --inventory tests/fixtures/catalog-release.json --settings config/platform.example.toml --format ada --out .data/ada-servers.json
```

For an actual release, use a private `config/catalog.local.toml`, your platform settings
and a complete Kubernetes v1 JSON List for a dedicated release containing only Service
and Deployment objects. Give each object an explicit namespace. Keep the inventory
outside version control. A catalog describes one read-only subset per Service. Each entry
must opt into approval and declare a read effect. Verify those semantics at the server
before approving the entry.

Both output modes reject
other object kinds and duplicate JSON fields. Do not remove unsupported workloads from
the inventory to make it pass. Verify that no other workloads share the Service selector
before enabling a route. The compiler cannot see resources missing from the file.

Keep each server name within 55 characters so the generated name including `catalog-`
fits a single DNS label. The combined server and tool name including `__` must also fit
64 characters. Tool names keep hyphens and underscores. A dot becomes an underscore.

The compiler requires an internal ClusterIP Service with one TCP port named `mcp`, a nonempty selector matching only the declared Deployment in the supplied inventory, and an exact image digest on its named container. The Deployment selector must match its pod labels. A named target port must resolve to one TCP port on a container or a restartable init sidecar. Numeric targets must be in range. The route uses the Service port. An image may include a version tag before its required digest. The entire reference must match the release.

The service must accept Streamable HTTP at `/mcp` behind mutual TLS with the internal certificate for its service DNS name. Keep the other components, sidecars and admission rules pinned and reviewed in the release. The compiler does not inspect live pods or validate signatures.

## Review each tool

Every entry in `tools` needs a matching `contracts` table in the catalog.
Use the exact description returned by the approved release. A rewording or
whitespace change requires review. Declare the expected structured result
as three groups of required fields. Empty groups use `[]` or `{}`.

```toml
[servers.contracts.service_health]
description = "Read requests, failures and p95 latency in milliseconds for one service over the last five minutes."
unsigned = ["requests", "failures", "p95_ms", "window_minutes"]
booleans = []
[servers.contracts.service_health.choices]
service = ["checkout", "billing"]
status = ["healthy", "degraded", "no-data"]
```

Field names start with an ASCII letter or underscore, then use letters, digits
and underscores up to 64 characters. A field belongs to exactly one group.
`unsigned` accepts unsigned 64-bit integers. `booleans` accepts true and false.
`choices` accepts only the listed strings. At least one field is required.
Unlisted fields, missing fields and free-form text results cannot supply this result.

A compatible HTTP client checks the description at discovery and validates the
structured object on each call. The HTTPRoute and gateway do not inspect tool
responses. Clients that do not consume the reviewed contract need their own checks.
The compiler does not update approvals from a live server. Review any change in
the description or result format before replacing the catalog and restarting clients.

## Outputs

Each entry produces an AgentgatewayBackend with the gateway client certificate, an HTTPRoute and a route-specific strict JWT policy. For `health` the exact resource path is `/mcp/health`. The corresponding discovery path is `/.well-known/oauth-protected-resource/mcp/health`. The generated client entry and audience refer to the same URL. The Ada output is a settings fragment.

Use the fragment only with an Ada build that supports Streamable HTTP, explicit tool lists,
optional servers and reviewed result contracts. A build supporting only command-based servers
cannot load these entries. Merge only the reviewed `mcp_servers` list into the client
configuration. Optional startup applies to the client alone.

The compiler checks all entries before writing any output. A failed validation leaves an existing output file intact. Routing assumes a dedicated release inventory. Run it again whenever the release changes. Keep removed routes under explicit lifecycle management.

## Before enabling routes

This command creates files only. The existing gateway and identity module default to the root resource. A maintainer must verify route policy precedence, configure each audience and verify exact metadata, sign-in, authorization, traffic limits, audit and isolation on the intended gateway version. A route or client tool list alone grants no permission. Each backend must enforce its own tenant scope and reject unavailable or unauthorized membership. Do not enable a shared service until those checks pass. The example remains outside Flux and the installed modules.
