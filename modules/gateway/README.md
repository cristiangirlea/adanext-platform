# gateway

The one MCP endpoint every client uses, `https://mcp.<domain>/mcp` (decision 0003). It refuses any
call that lacks a valid access token from the identity module, and it tells clients where to sign
in (RFC 9728 protected resource metadata).

## What it installs

- Certificate `mcp-tls` for `mcp.<domain>`, from the issuer `platform` (the certificates module),
  which cert-manager renews.
- Certificate `agentgateway-backend-client`, the gateway's client certificate for its backends,
  from the issuer `platform-internal` (decision 0020): a backend module sets it on its static MCP
  target (`static.policies.tls.mtlsCertificateRef`), so the gateway presents it and checks the backend's own
  certificate against the internal CA in the same Secret. Its usage is client authentication only.
  The controller passes a renewed certificate to the proxy without a restart.
- Gateway `agentgateway-proxy` in `agentgateway-system` (class `agentgateway`), with one plain-HTTP
  listener; TLS ends in front of it. Its Service is ClusterIP: the ingress is the only way in.
  Its AgentgatewayParameters run two replicas, spread over nodes where there are several, with a
  disruption budget that drains one at a time. Any replica serves any call: the controller gives
  every replica the same key for session ids, and the limits are counted once for all (decision
  0017). The telemetry module's `GatewayReplicasMissing` warns when fewer than two answer; change
  that rule with the count.
- AgentgatewayPolicy `mcp-auth` on the whole Gateway, so every route is closed unless the call
  carries a token that:
  - is signed by the identity module's realm (keys fetched in the cluster through the `keycloak`
    Service, cached for 5 minutes);
  - has the issuer `https://auth.<domain>/realms/mcp` and the audience `https://mcp.<domain>/mcp`;
  - has not expired.
- The policy's resource metadata names the identity module as the authorization server, so MCP
  clients sign in there directly with the client `mcp-clients`.
- A ReferenceGrant in `keycloak` that lets the policy use the `keycloak` Service.
- NetworkPolicy `agentgateway-proxy`: any pod may reach the listener (port 80) and the readiness
  port; only the telemetry module's collector may read the metrics port, since its metrics are
  labelled by company. A new listener's port must be added there.
- Service `agentgateway-proxy-metrics`: headless, it answers with each proxy pod's address on the
  metrics port (15020), so the telemetry collector finds every replica by name without reading the
  Kubernetes API. It lists pods that are not ready too, so a replica that stops answering is still
  scraped and `GatewayDown` fires for it. Only the proxy's pods carry its selector's label; the
  controller's do not.
- AgentgatewayPolicy `access-log` on the whole Gateway: one console line per request in the OTel
  field set, each with the caller's `company` (`unknown` without a valid token). It removes the
  query string (`url.query`; a client may put a token or key there), the MCP resource URI (it may
  hold a query) and the error texts (they may quote a request or a backend's answer); the reason
  and the status stay. The gateway uses one access-log policy per request, and one on a listener
  comes before one on the Gateway: the telemetry module replaces this one on each listener with
  the same fields plus an export to its collector (decision 0012). No other module may set an
  access log.

- AgentgatewayPolicy `mcp-limits` on the whole Gateway: what one user, and one company with all
  its users, may send, and how large a request may be (the settings' `[limits]`, decisions 0016
  and 0017). See "Limits" below.

Routes come from the modules that serve something (`mcp-test` now, the server catalog later).

## Check group permissions locally

Use this offline check before proposing a group rule. Run from the checkout with
the [example policy](../../config/permissions.example.toml) and a synthetic directory.

```bash
python -m platformctl permissions config/permissions.example.toml \
  --directory tests/fixtures/permissions/directory.toml \
  --company acme --subject operator --server inventory --list
python -m platformctl permissions config/permissions.example.toml \
  --directory tests/fixtures/permissions/directory.toml \
  --company acme --subject visitor --server inventory --tool service_health
```

The first command prints `["list_regions", "service_health"]`. The visitor belongs
to two teams. One explicitly denies `service_health`, so the second prints `deny`
and exits with code 3. An allowed tool prints `allow` and exits with code 0.
Invalid files or names produce an error on stderr and exit with code 1.

Each `[[rule]]` names an exact server, tool, full group path and effect (`allow`
or `deny`). Server and tool names use ASCII letters, digits, dot, underscore and
hyphen. The first path segment is the company. A rule for `/acme/operations`
includes `/acme/operations/emea` and excludes `/acme/operations-west`. Only
a matching allow with no matching deny grants access. Set `rule = []` for no grants.

The separate [directory fixture](../../tests/fixtures/permissions/directory.toml)
lists suspended companies and one `[[member]]` per company and subject. Use the
subject from the platform realm. Only active accounts with matching groups
can qualify. An absent account or a suspended company gets an empty list.
Invalid or unavailable data stops the check. Keep local copies under `.data/`.

The checker reads the directory for each operation. Repeat the check after
changing membership. A previously listed name grants nothing on a later call.
The operator supplies the inputs, so this command cannot authenticate a user or
establish how recently a directory was synchronized. It lists permitted policy
names without querying an MCP server. It makes no cluster changes. Approval for marked tools remains a separate requirement.

## Enforce a local Keycloak snapshot

To enforce group rules continuously and for every user, use the [access](../access/) module. The
commands below remain for a one-off check of a few accounts.

On an isolated local installation, a maintainer can bind a short-lived
[tool policy](https://agentgateway.dev/docs/kubernetes/latest/documentation/mcp/tool-access/)
to one `AgentgatewayBackend` in `agentgateway-system`. This is opt-in. The command
reads Keycloak and prints JSON. Only the separate apply step changes the cluster.

Use a Keycloak pod with a signed-in `kcadm` as described in the
[identity guide](../identity/README.md). Use only the platform `mcp` realm. Run `companies.py prepare` before assigning
an administrator-managed `company` attribute to a local test user. Verify the
company after assignment. Importing the realm alone does not prepare that profile.
Put the lowercase Keycloak user IDs you intend to include in a private TOML
roster under `.data/`. These are local user UUIDs, not usernames or company
provider IDs. The roster selects accounts. Keycloak supplies the enabled flag,
company and group paths. To suspend a company, add its alias to
`suspended_companies` and refresh the policy.

```toml
subjects = ["00000000-0000-0000-0000-000000000001"]
suspended_companies = []
```

For a test user in `/acme/sales/emea`, save the following rule in
`.data/rules.toml`. A rule's server must equal the backend name.

```toml
[[rule]]
server = "mcp-test"
tool = "echo"
group = "/acme/sales"
effect = "allow"
```

From the checkout, set `CONTEXT` and `POD` to the same test installation and
use the actual user ID in `.data/roster.toml`. Check the generated policy's
target before applying. It contains subject IDs and company names. Protect
the file and access to the policy as directory data.

```bash
python -m modules.gateway.admin.directory_policy .data/rules.toml \
  --roster .data/roster.toml --backend mcp-test --valid-for 180 \
  --context "$CONTEXT" --pod "$POD" > .data/directory.json
# Only after successful rendering and review
kubectl --context "$CONTEXT" apply -f .data/directory.json
```

The gateway matches the verified company and subject and checks the requested
tool name against the permitted names. The generated rule uses `Require`, so a separate allow cannot replace this
check. Membership in the token cannot grant
access. Matching tools are visible in discovery and callable subject to other
checks, including fresh sign-in. An empty roster or no matching grant denies
all tools on that backend. Keep the policy installed. Deleting it removes
this restriction.

Refresh by rendering and applying again. Membership changes take effect after
the new policy reaches the gateway replicas. The old grants expire even if
the refresh fails. Lifetime is 30 to 300 seconds from the **start** of
collection, including read and rollout time. Keep clocks synchronized. The
gateway compares its request time with the deadline set by the operator's
clock. A slow gateway clock can extend access by the clock difference.
A failed render produces no policy. The previously applied one retains its
original deadline. Never rely on a failed first install to restrict a backend.

Use up to 32 subjects, 32 suspended companies, 100 groups per active account and
100,000 bytes of generated JSON. The command rejects incomplete group counts,
duplicate group IDs, missing accounts and invalid company paths. Reads are
sequential and can span directory changes. Limit the roster to what fits
inside the lifetime. The renderer runs once. The optional command below
repeats the refresh. Neither provides immediate revocation or a production
directory service.

### Refresh a local policy automatically

The optional foreground command below renews one existing policy for a fixed
number of cycles. Use a single writer. Stop the process before any manual
change to that policy. It never installs a backend, runs a command in a pod,
creates a policy or deletes one.

**Prepare the installation before exposing the backend.** Use the manual
renderer above with an empty roster (`subjects = []` and
`suspended_companies = []`) to install a policy that denies every tool.
Inspect the target and the `false` expression. Verify that the policy is
accepted and attached and that a valid test user sees no tools and cannot
call them. A missing policy provides no protection.

Keep the following identities separate.

- Use a local Keycloak CLI executable with a dedicated configuration signed
  in to the correct installation. The directory identity needs read access to
  users, their group paths and group counts in the `mcp` realm. Use a
  [read-only role](https://www.keycloak.org/docs/latest/server_admin/index.html)
  such as `realm-management`'s `view-users` with no management
  roles. Protect the configuration as a credential. Arrange private access to
  the administrator endpoint separately. The public realm URL does not expose
  it. Do not copy the administrator's pod session.
- Use a dedicated Kubernetes context. Bind a namespaced Role with only the
  following resource rule for the example backend. The identity does not
  need to list policies or read Secrets. Kubernetes restricts the resource
  name, not the fields that a patch can modify. Protect access accordingly.

```yaml
apiGroups: ["agentgateway.dev"]
resources: ["agentgatewaypolicies"]
resourceNames: ["directory-mcp-test"]
verbs: ["get", "patch"]
```

For a dedicated service account in the local `mcp` realm, configure a
confidential client with service accounts enabled. The tested Keycloak
26.8.2 setup used `basic` and [`kc-admin-api`](https://www.keycloak.org/docs/latest/upgrading/)
as default client scopes. The Admin REST API checks the latter scope and
audience. Assign `realm-management`'s `view-users` role to the service account.
The local realm has no default `roles` scope. On this reader client only, use
a **User Client Role** mapper for `realm-management` with a multivalued string
access-token claim named `resource_access.realm-management.roles`. Leave
the public MCP client unchanged. Sign the reader in again after setup.

Before starting the loop, check the reader from the same private connection
using a roster member's UUID. Confirm the count matches the expected group
memberships. Resolve an authentication or permission error before proceeding.

```bash
"$KCADM" get "users/$SUBJECT/groups/count" -r mcp --config "$READER_CONFIG"
```

With the normal roster and rules from the example, use the local executable
path, reader configuration and restricted context for the same installation.

```bash
python -m modules.gateway.admin.directory_refresh .data/rules.toml \
  --roster .data/roster.toml --backend mcp-test \
  --context "$WRITER_CONTEXT" --kcadm "$KCADM" --reader-config "$READER_CONFIG" \
  --valid-for 120 --every 30 --cycles 10
```

Each cycle requires the installed policy to report `Accepted` and `Attached`
as true for its current generation. The status must describe the
`agentgateway-proxy` Gateway in `agentgateway-system` and come from
`agentgateway.dev/agentgateway`. A missing `observedGeneration` stops the
run. The lifetime starts before the first file read. The command re-reads
both files and Keycloak and submits a
[JSON Patch](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_patch/)
for the tool expression. The patch tests the policy UID and resource version.
A concurrent change during
the read stops the update. A replacement or spec change between cycles
stops the run. The temporary patch file contains directory data. Use a
private temporary directory.

Use 1–100 cycles and an interval from 5 seconds to half the lifetime. Timing
is measured between cycle starts. Slow cycles run sequentially and can leave
a gap in access. A read failure stops the command without extending the
existing deadline. A write timeout has an uncertain outcome. If the deadline
passes while submitting the patch, the command stops even if the API applied
it. Inspect the policy and its status before restarting. A successful
submission does not confirm rollout. On exit, grants last only until their deadline.

On a disposable installation, repeat the verification below while the
command runs. Change membership in Keycloak without manually reapplying a
policy. Record how long both discovery and invocation take to change on
each replica. Check that the same token regains access after restoration.
Stop the test reader, confirm the command fails without advancing the
deadline and verify that access ends on the gateway clock. Keep other
policies, the shared cluster and production identities out of this check.

### Verify on a local gateway

Use a synthetic account on an isolated installation, with an access token that
will outlive the policy. Keep the same token for steps 1 to 3. Use a short
lifetime for the last refresh so the token stays valid until after expiry.

1. With the example rule and a nested member, confirm that `tools/list` includes
   `echo` and that `tools/call` returns the supplied test message.
2. Remove the membership in Keycloak. Refresh the policy and wait for rollout.
   Verify that discovery omits `echo` and the call is refused. Restore membership,
   refresh again and check that both operations recover.
3. Stop refreshing. Verify that the gateway clock has passed the deadline
   while the token is valid. The tool must disappear and the
   gateway must refuse the call.
4. Separately, grant `get-env` to a second test group while keeping `echo`
   available to the same user. Confirm both calls work with a fresh sign-in.
   Keep the directory policy current. After the approval window, refresh the
   access token and verify that it retains the original `auth_time`. Require
   the specific fresh-sign-in refusal for `get-env` and a successful `echo`
   with that valid token. An expired token or a failed list is inconclusive.
   Keep the test response private.

## Check a local model route

Run the loopback example from the checkout with Python 3.11 or later.

```sh
python -m unittest discover -s tests -p model_route_test.py -v
```

The test starts two temporary HTTP listeners on the IPv4 loopback interface. One runs
[`LocalRoute`](admin/model_route.py), the other simulates a text model. The adapter takes a
[validated registry](../../docs/registry.md), a required authentication callback and a map of
provider names to local ports. The callback validates a bearer credential and returns a
`Scope(company, application, environment)` or `None`. Only the test supplies a lookup of
synthetic identities. No user login or cluster is needed.

A client sends `POST /v1/chat/completions` with a JSON body like this one.

```json
{"model":"summary","messages":[{"role":"user","content":"Summarize this note."}]}
```

The verified scope selects `summary-test` or `summary-live` in the example registry. The provider
receives the deployment name, text messages and the boolean `stream` flag, plus an output
limit when quotas are configured. By default
the client receives one assistant reply under `summary`. Requests and non-streaming responses
are limited to 256 KiB each. Both the client and provider sockets have a five-second
I/O timeout by default. Set a positive value up to 300 seconds per operation. The timeout
applies separately to each socket operation.

The request needs one bearer credential, one JSON content type and one decimal content length.
Use an uncompressed body. Invalid framing or a malformed alias returns 400, an unsupported
media type returns 415, and a client body read timeout returns 408. An oversized upload returns
413. For an early refusal the adapter finishes sending the error before briefly discarding
in-flight bytes, without parsing them or contacting a provider.

An unrecognized credential returns 401. A denied route returns 403 before contacting a provider.
An unavailable verifier or unconfigured provider returns 503. Provider throttling returns 429
with `provider_rate_limited`, an invalid provider reply returns 502, and a provider timeout returns
504. The adapter makes one attempt and keeps credentials and provider diagnostics out of replies.

### Run a local model service

From the checkout, use the isolated Python environment described under
[workload verification](#verify-model-workload-tokens-from-a-local-signing-key-snapshot).
Start one process per deployment. Supply a trusted TOML file outside the repository.
Resolve relative paths from that file's directory. Keep credentials out of the TOML.

```toml
registry = "registry.toml"
listen_port = 8081
provider_port = 8082
timeout = 30
output_tokens = 128

[identity]
issuer = "https://issuer.example.invalid/realms/workloads"
audience = "model"
snapshot = "keys.json"

[[binding]]
subject = "notes-service"
client = "notes-client"
company = "acme"
application = "notes"
environment = "live"

[store]
address = "192.0.2.1"
port = 6379
server_name = "store.example.invalid"
ca_file = "ca.crt"
cert_file = "client.crt"
key_file = "client.key"
```

Use the [example registry](../../config/registry.example.toml) to see how this binding
selects `summary-live`. Replace the placeholders with your own registry, workload identity,
signing snapshot and dedicated quota store files. Require client certificates at the store
and allow PING alongside the reservation commands. Start a compatible local provider on
the configured port with token counting enabled. All aliases reachable through the bindings
must use one provider and deployment. Leave room for input in every registration's token budget.

```sh
python -m modules.gateway.admin.model_service service.toml
```

The service binds only to IPv4 loopback. Use `listen_port = 0` for an assigned port.
Standard output carries the listening port followed by best-effort JSON chat events.
Protect these logs as application metadata. Slow readers can lose records when the queue
of 256 events fills or the process exits. Use the chat request above with a workload bearer
token. The timeout in seconds applies to client and provider I/O (positive, at most 300).
The store has its own five-second deadline.

- `GET /livez` returns 200 while serving.
- `GET /readyz` returns 200 with fresh keys, an open provider TCP port and an authenticated
  store PONG. Otherwise it returns 503. It never counts tokens, reserves quota or generates
  text. Verify the provider's model and counting behavior with an authorized request.
- Key loading starts in the background. Missing or stale signing data keeps the process
  unready until a successful refresh.
  Restart for other configuration or certificate changes. Interrupt or send SIGTERM to
  stop accepting requests and allow up to ten seconds for handlers to finish.
  The process then waits up to one second each for key refresh and logging to stop.
  On Windows use Ctrl+C or Ctrl+Break.

This process does not install a cluster route, a key publisher or a store.

### Build a local model service image

This optional Linux amd64 image runs the loopback service as UID and GID 65532.
It needs the same registry, signing snapshot, provider and quota store as the process above.
Keep the provider in the same private network namespace. A published container port alone
cannot reach the loopback listener.

Use a clean checkout, Python 3.11 or later and a new scratch directory outside the
repository on a filesystem that supports hard links. Use regular input files without links.
In Bash, set `scratch` to its absolute path. First obtain the base and four
[hash-pinned wheels](admin/model-image/requirements.txt) on a connected machine.
Skip this step if the same inputs are already available.

```sh
docker pull --platform linux/amd64 python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
python -m pip download --only-binary=:all: --require-hashes --no-deps \
  --platform manylinux_2_34_x86_64 --platform manylinux2014_x86_64 \
  --implementation cp --python-version 3.12 --abi cp312 --abi abi3 \
  -r modules/gateway/admin/model-image/requirements.txt -d "$scratch/wheels"
```

The remaining steps use the local Docker builder with the base cached. Use the generated
archive as the build context. It contains only the recipe, lock, verified wheels and
runtime sources. The helper prints its SHA-256 digest and refuses to replace an archive.

```sh
python -m modules.gateway.admin.model_image "$scratch/wheels" "$scratch/context.tar"
docker build --pull=false --network=none --platform=linux/amd64 \
  --iidfile "$scratch/image.id" - < "$scratch/context.tar"
```

Place `service.toml` and its referenced files in a dedicated directory outside the
checkout. Give the service user read access. Set `config` to that directory's absolute
path. Use relative paths inside the configuration. The image contains no operator settings.
Start a private instance with no external network or published ports.

```sh
docker run --rm --pull=never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --pids-limit 48 --memory 256m \
  --mount "type=bind,source=$config,target=/config,readonly" "$(cat "$scratch/image.id")"
```

For this isolated check, use a loopback store address and a dedicated TLS server name.
The process stays unready until its dependencies are available. Start trusted test fixtures
in the same network namespace using `--network container:<service-id>`. Keep the store's
server key and the issuer's signing key outside the service mount. Run the chat client in
that namespace and confirm that a second request against a one-request window gets
`request_limit`. Stop the service with `docker stop --time 16 <service-id>`.
This procedure creates no cluster resources and publishes no image.

### Bind a workload to an application

Use `WorkloadBindings` as the authentication callback when the local adapter serves
registered workloads. The operator supplies a thread-safe token verifier and binds each
subject from a trusted issuer to one client and one registered scope. For example, with
the [example registry](../../config/registry.example.toml) already loaded as `registry`:

```python
from modules.gateway.admin.model_identity import Binding, WorkloadBindings
from modules.gateway.admin.model_route import LocalRoute, Scope

def model_server(registry, verify_workload, ports):
    authenticate = WorkloadBindings(
        registry, [Binding("worker-001", "notes-client", Scope("acme", "notes", "test"))],
        verify=verify_workload, issuer="https://auth.example.invalid/realms/workloads",
        audience="https://models.example.invalid",
    )
    return LocalRoute(registry, authenticate, ports)
```

The verifier runs on every request. It must validate the signature against the trusted
issuer's keys, token type, validity period and eligibility as a workload credential
before returning a dictionary of claims. Return `None` for invalid credentials and raise
on verifier outage. Never pass decoded, unverified claims. Use a dedicated model audience
separate from MCP. This helper installs no keys, issuer or Kubernetes policy.

The adapter requires the configured issuer (`iss`) and a single exact audience (`aud`,
a string or one-element list). Missing or malformed identity claims return 401. For
verified identities, the subject (`sub`), authorized client (`azp`) and `company` must
match one binding. An unbound identity returns 403 before quota or provider work.
Only the binding selects the application and environment. The registry still checks
the requested alias. Use a separate subject for each environment.

Startup rejects an empty binding list, duplicate subjects and unregistered scopes.
Build a new adapter with the same registry snapshot used to validate the bindings
when registrations or bindings change. Run the local fixture checks with
`python -m unittest discover -s tests -p model_identity_test.py`.

### Verify model workload tokens from a local signing-key snapshot

For Keycloak service accounts, the optional verifier uses PyJWT to check RS256 signatures
and validity times. Install the pinned packages in an isolated Python environment for
this adapter. The CLI and the default test suite need no additional packages.

```sh
python -m pip install 'PyJWT[crypto]==2.15.1' 'cryptography==51.0.1'
python -m modules.gateway.tests.workload_tokens
```

A trusted operator must publish a read-only local JSON file for the configured issuer.
Fetch its public keys from the trusted issuer on a timer, verify the issuer connection,
then atomically replace the file. The [publisher below](#publish-model-signing-keys-from-a-realm) can do this. Write only
these fields and never copy private keys or tokens.

| Field | Required value |
| --- | --- |
| `issuer` | Exact configured issuer, also checked on the signed token |
| `refreshed_at` | Integer Unix seconds of a successful issuer fetch, increasing with each update |
| `keys` | Nonempty list of public keys with exactly `kid`, `kty` (`RSA`), `alg` (`RS256`), `use` (`sig`), `n` and `e` |

Select the issuer's RSA signing keys of at least 2048 bits. Each key must have a unique
identifier. Publish a new timestamp only after a successful fetch, even when the keys
are unchanged. Keep both keys during the overlap in [decision 0011](../../docs/decisions/0011-signing-keys-refreshed-on-a-timer.md).
Use a regular file on local storage. Restrict write access to the publisher.

```python
from modules.gateway.admin.model_identity import WorkloadBindings
from modules.gateway.admin.model_verifier import workload_verifier

def serve(registry, bindings, path, issuer, audience, run):
    keys = workload_verifier(path, issuer=issuer, audience=audience)
    with keys.refreshing():
        authenticate = WorkloadBindings(registry, bindings, verify=keys,
                                        issuer=issuer, audience=audience)
        run(authenticate, keys.ready)
```

Pass the authentication callback to the local route and check the readiness callback
before serving traffic. The context loads at startup, refreshes every five minutes and
joins its worker on exit. Requests use only the last accepted snapshot. An unknown
key returns 401 without reading the file or contacting the issuer. A missing, invalid
or older update cannot extend the previous snapshot's 15-minute lifetime, measured
from the issuer fetch. Without a fresh snapshot, readiness is false and authentication
returns 503. Keep the publisher and gateway clocks synchronized. Files larger than
256 KiB are rejected.

Configure the issuer to assign `kind=workload` only to authorized service accounts.
The verifier requires `typ=Bearer`, `iat`, `exp`, a single dedicated audience and the
issuer and binding claims above. Keep the issuer, audience and binding checks consistent
between the verifier and the adapter. Run
`python -m unittest discover -s tests -p model_keys_test.py` for the standard-library
snapshot and outage tests. The signed acceptance above uses temporary RSA keys.
Neither command changes an installed gateway.

### Publish model signing keys from a realm

Use one trusted publisher per realm, separate from the model service. Run it from
the checkout in the same kind of isolated Python environment as the verifier.
It needs read access to a trusted CA bundle for the issuer and exclusive write access
to a dedicated local directory. Create that directory first. Use the same user for
the publisher and reader on Unix, since the replacement file is private.

```sh
python -m modules.gateway.admin.model_publisher \
  https://issuer.example.invalid/realms/workloads issuer-ca.crt snapshot-dir --watch
```

Set `identity.snapshot` to the reader's path to `snapshot-dir/keys.json`. Mount the
directory read-only in a service container so atomic replacements become visible.
A single-file mount can keep the earlier file. Do not mount the publisher's CA bundle
or grant the model process write access to the snapshot directory.

The operator supplies the exact HTTPS realm issuer. The publisher requests only its
`/protocol/openid-connect/certs` endpoint with server name and chain verification.
It sends no credentials and follows no redirects. It reads at most 256 KiB of key data
and rejects a fetch or validation taking over five seconds. The socket timeout bounds
individual I/O operations. It does not impose a hard deadline on DNS resolution.
Only public RS256 signing fields enter the snapshot. Standard certificate metadata is
discarded. Retain the old and new signing keys at the issuer during rotation.

Without `--watch` the command runs once and exits nonzero on failure. With it, the first
attempt runs immediately and the next runs five minutes after each attempt. A failed
fetch, invalid set or failed replacement leaves the previous file and timestamp in place.
An existing file must belong to this issuer and have an older timestamp. Check file
ownership, issuer and clock if refresh fails. Use Ctrl+C to stop the publisher.

Publisher and service refresh independently. Follow [decision 0011](../../docs/decisions/0011-signing-keys-refreshed-on-a-timer.md)
and confirm every reader has loaded the new key before activating it. Keep the old key
published until its last token expires. A failed publisher cannot extend the reader's
15-minute freshness window. Readers can recover at the next successful reload.

### Stream text and cancel a local request

Set `"stream": true` in the same JSON request with text messages and a content length.
The local adapter uses the same identity and
registration checks. To run the streaming example and its cancellation tests, use
`python -m unittest discover -s tests -p model_stream_test.py -v`.

The provider must send `text/event-stream` with one JSON `data:` line per event, a single
choice at index zero and the exact deployment name. The client sees text deltas under the
approved alias. For the first event only, the gateway converts an assistant delta with
`"content": null` and no other fields besides the role into `{"role": "assistant"}`.
This opening event must have no finish reason. Later text must be a string.
A successful stream ends with a stop or length choice followed by
`data: [DONE]`. Until the first valid event, failures use the HTTP statuses above. After that,
an interrupted stream sends a JSON error event when possible and closes without a done marker.
Treat any stream without the marker as incomplete.

Allow 64 KiB per input line and 4 MiB each for the upstream and downstream event data.
A stream has a 120-second deadline in addition to the socket timeouts. Keep the connection
open for one request. Closing either the request side or the whole connection cancels the
upstream connection, even while the provider is
idle. The provider is responsible for stopping its own computation when that connection closes.

Use only synthetic data on this local HTTP path. It installs no Kubernetes route, performs no
Keycloak verification on its own and enforces no budgets. The deployed gateway still serves MCP.

### Check shared model budgets locally

Run `python -m unittest discover -s tests -p model_quota_test.py -v` from the checkout.
The test starts two local adapters and a temporary Valkey container without network access.
It uses the image pinned by the ratelimit module and removes the container after the run.

For a local check, pass `quota=ValkeyQuota(evaluate, count_input, output_tokens)` to
`LocalRoute`. Import the adapter from `modules.gateway.admin.model_quota`.

- Supply a thread-safe, time-bounded Valkey `evaluate(script, numkeys, key, *args)` callable
  returning an integer. Use the same dedicated store for every replica. Only a registration
  digest, counts and a duration reach the store.
- Supply a trusted `count_input(provider, deployment, messages)` function that includes the
  model's message formatting. The fixture uses synthetic counts. Configure a positive output
  allowance supported by the deployment. The adapter sends it as `max_tokens` and reserves
  that amount plus the estimated input. Counts must fit the exact integer range 1 to 2^53 − 1.
- The first accepted request opens a 60-second window shared by both modes and all aliases of
  one company, application and environment. One atomic check reserves both budgets or neither.
  A refusal returns 429 with `request_limit` or `token_limit` before generation.
  A counter or store error returns 503 with `quota_unavailable`. A provider 429 keeps the
  distinct `provider_rate_limited` code.

An accepted reservation lasts until the window expires, including on a failed or cancelled call.
If the store accepts a reservation but its reply is lost, the gateway returns 503 without starting
generation. The reservation can still count until expiry. Do not retry the store operation.
These counts measure reservations. They do not measure actual generation or calculate charges.
The provider must respect the output bound. Store loss or eviction loses reservations, so use
a non-evicting store for this check. All replicas must use the same registry and counter rules.
Without the adapter the local example only checks routing.
The installed gateway's user and company limits are unchanged.

### Connect the model budget to Valkey over mutual TLS

For a dedicated store, supply `QuotaStore` as the evaluator. Use the same non-evicting
store and quota rules for every replica. Keep the existing user and company limiter separate.

```python
from modules.gateway.admin.model_quota import ValkeyQuota
from modules.gateway.admin.model_store import QuotaStore

def model_budget(address, port, server_name, ca_file, cert_file, key_file, count_input, output_tokens):
    evaluate = QuotaStore(address=address, port=port, server_name=server_name,
                          ca_file=ca_file, cert_file=cert_file, key_file=key_file)
    return ValkeyQuota(evaluate, count_input, output_tokens)
```

Set the operator-controlled address to a numeric IP and the port to the store's TLS port.
Use the server name from the certificate's subject alternative names. Mount the CA bundle,
client certificate chain and matching unencrypted private key as read-only files accessible
only to the service. Require client certificates at Valkey and trust only the dedicated client
CA. Restrict store access to the adapters. The client sends no password. Recreate it when
addresses or certificates change.

Each reservation uses a fresh connection with a single five-second deadline for connection,
TLS, write and reply. Set `timeout=` in seconds up to 300. The only supported commands are the fixed
single-key reservation and a readiness PING. A failed handshake, unavailable store or unexpected result stops
generation with `quota_unavailable`. There is no redirect, plaintext fallback or retry.

Run `python -m unittest discover -s tests -p model_store_test.py` with OpenSSL and Docker.
The test generates temporary certificates, exposes a disposable store on an ephemeral
loopback port, and checks two adapters against the same window. No store is installed.

### Share one provider slot across local replicas

The optional [admission helper](admin/model_admission.py) coordinates clients using the
same dedicated, non-evicting mutual TLS Valkey store. To enable it in the local service
or its image, set `admission_wait_ms = 3000` at the top of each service configuration,
before any TOML tables. Use an integer from 1 through 10000. Omitting the setting
keeps immediate dispatch and the original event format. All replicas must opt in and
agree on the provider and deployment names to coordinate.

Both ordinary and streaming requests wait after authentication and route validation.
The gateway verifies the binding again on grant, then counts input and reserves quota.
It holds the slot through the response, attempts renewal every three seconds, and
releases on exit. A disconnected waiter, full queue (429 `admission_full`), expired
wait (503 `admission_timeout`) or failed admission exchange (503 `admission_unavailable`)
stops before counting or reserving. The wait limit covers acquisition only. Budget
refusals and upstream `provider_rate_limited` remain distinct. A known grant loss
blocks the next reservation or generation. Work already sent can finish and existing
reservations remain charged. No operation is retried.

Events for attempts that reach admission include integer `admission_wait_ms` and
`admission_lost`. The latter flags uncertain renewal or release, even if the response
already completed. Neither field includes a ticket or prompt. Run
`python -m unittest discover -s tests -p model_dispatch_test.py` with Docker and
OpenSSL to exercise both request modes with a temporary store.

Construct an `AdmissionStore` using the quota client's connection settings with a timeout
of at most five seconds. Pass it to `Admission(store, wait_ms=...)` with a wait from
1 through 10000 milliseconds. Supply a resolved registry route and a cancellation
callback to `acquire(route, cancelled)`. Release the returned ticket in a `finally` block.

- One provider and deployment pair shares one slot across cooperating clients. Only
  opaque digests of the deployment and registration, random ticket IDs and deadlines
  enter the coordination key. Admission uses a separate fixed EVAL operation with TIME,
  GET, PTTL and SET. It does not consume quota.
- At most 32 tickets may wait per deployment and four per registration. Each registration
  keeps arrival order. After a turn its remaining tickets move behind other waiting
  registrations. Only the head can claim a free slot, so a stopped waiter can delay
  others until its deadline.
- The client polls every 100 milliseconds between operations. Cancellation is checked
  before polling and after a grant. Handle `QueueFull`, `WaitExpired`, `Cancelled` and
  then `AdmissionError`. A failed store exchange stops the attempt. Cleanup can take
  up to another 250 milliseconds and a failed cleanup leaves expiry to the store.
- A grant expires after 15 seconds on the store clock. For longer calls renew well
  before expiry with `renew(ticket)`. A stale release cannot clear a successor's grant.
  If ownership becomes uncertain, stop new dispatch and never replay a request.
  Lease expiry cannot stop generation already running on a provider. External callers,
  store state loss and clock jumps can also affect actual capacity.

Run `python -m unittest discover -s tests -p model_admission_test.py` with Docker
and OpenSSL. The test uses two independent clients and a temporary store.

### Compare a local model's input estimate with its usage report

For a single trusted llama.cpp deployment, pass
`LlamaCppCounter(provider, deployment, port)` from `modules.gateway.admin.model_route`
as the quota's `count_input`. Match all three values to the registry route and local provider
port. The counter's `timeout=` sets the limit in seconds for each socket operation.
The default is five seconds. Allow longer for a cold start. This places no overall
deadline on the count request.
Use only synthetic messages. Even a request denied by the budget sends its messages to the
local count endpoint and can load the model. The endpoint receives no client credentials.

Verify the model and template before use. Compare `POST /v1/messages/count_tokens` with
`usage.prompt_tokens` from chat completions for representative messages. A missing or
invalid count stops the call with `quota_unavailable`. There is no fallback estimate.

With this counter, an accepted reservation adds `reserved` to the local event. Its
`input_tokens` and `output_tokens` are the count and allowance. On completion, a valid
provider report adds `reported` with the corresponding actual counts. Streaming asks for
one optional usage event after the final choice and before `[DONE]`. The gateway consumes
it locally. Missing or invalid numbers leave `reported` absent. Compare the two sets of
counts to spot drift. Reports never change a reservation or appear in client responses.

Run `python -m unittest discover -s tests -p model_usage_test.py` for the loopback fixtures.

### Correlate a local chat request

Each chat POST gets a fresh ID. When the gateway sends a response it includes the ID in
`X-Trace-Id`. The gateway puts the same ID in
the provider's `traceparent` header and ignores client tracing headers. Pass a fast,
thread-safe callback as `sink=` to `LocalRoute` to receive one local event when each POST ends.
Without a sink the gateway still sends the IDs. No collector is installed or contacted.

The event contains `trace_id`, `elapsed_ms`, `status` and `outcome`. After a successful
lookup it also includes the registered company, application and environment. It omits
headers, URLs, messages, replies and exception text. The status is null if no response
headers were sent. Check the outcome even on 200. A stream can end with `provider_error`,
`provider_timeout` or `client_disconnected` after the first token. Only `completed` means the
gateway wrote the full result. A 429 distinguishes `request_limit` and `token_limit` from
`provider_rate_limited`. Sink delivery is synchronous and best effort. A raised exception
drops the event without repeating the call.

Run `python -m unittest discover -s tests -p model_trace_test.py` from the repository root
to check both modes against loopback providers.

## Limits

Each user (`jwt.sub`) has a bucket of `user_burst` plus `user_requests_per_second` calls, refilled
by `user_requests_per_second` every second; each company (`jwt.company`) has one of its own for all
its users together. A call counts against both, the user's first. A call refused by the company's
limit is given back to the user's, and a user over their own limit never spends their company's.
The token check runs before the limits, so a call without a valid token is refused (401) without
charging any bucket.

Those buckets are in each replica, and shape bursts. A call they let through is then counted once
for all replicas by the [ratelimit](../ratelimit/) module's service: for each user and each company,
a one-minute window holds `requests_per_second × 60 + burst` calls. A call it refuses gets the same
answer as one a bucket refuses. If the service does not answer, the call goes on (fail open) and
each replica's buckets are the limit until it is back. While the service is not ready the telemetry
module's `RateLimitDown` says so; while it is ready but counts none of the calls the gateway serves,
`RateLimitUnreachable` does, and the gateway logs a warning per call. The ratelimit module's README
says how the counts work.

What the pinned gateway does, measured against a test server:

| Case | Answer | Metrics (`agentgateway_requests_total`) |
|---|---|---|
| Over a limit: a request with a JSON-RPC id, such as `initialize` or `tools/list` (measured) | 200 with a JSON-RPC error: code `-32003`, "rate limit exceeded", `retryAfterSeconds` in its data; `x-ratelimit-limit`, `-remaining` and `-reset` headers | `status="200"`, `reason="RateLimit"`, `backend="unknown"` |
| Over a limit: a `tools/call` (measured) | 200 with a tool result marked `isError`, its text "rate limit exceeded (retry after Ns; ...)" | the same |
| Over a limit: a request without a JSON-RPC id, such as a notification (measured), the GET event stream or a body too large to read | 429 | `status="429"`, `reason="RateLimit"` |
| A request body larger than `message_bytes` | 413, "request body too large" | `status="413"`, `reason="MCP"` |
| A tool answer sent as one JSON reply larger than `message_bytes` (an answer sent as an event stream is not held, and passes) | 500 with a JSON-RPC error `-32603`, "failed to send message" | `status="500"`, `reason="MCP"`, the backend's label |
| No valid token | 401, no bucket charged | `status="401"`, `reason="JwtAuth"` |

So a refused call is visible by its reason, not its status: the telemetry module's
`GatewayCompanyLimited` and the gateway dashboard's "Calls refused by rate limits, by company" read it.
The service-level objectives leave refused calls out: the platform did not fail them, and a client
retrying in a loop must not hide real failures among thousands of refusals, nor spend the latency
budget when a slow upload is refused late (decision 0016).

Two more reasons come before the limits, in the pinned gateway's source: the resource metadata
(`/.well-known/oauth-protected-resource`) that `mcp-auth` answers itself, without a token, is
counted with `reason="DirectResponse"`, and a path no route matches with `status="404"`,
`reason="NotFound"` and `route="unknown"`. Neither is charged to a bucket.

Limits to know:

- The shared windows are fixed minutes, so across the turn of a minute a client may send up to
  two windows' worth; each replica's buckets still bound every burst.
- While the shared count is down, each replica keeps its own buckets, so a user may get up to the
  limits once per replica.
- A replica keeps at most 65,536 buckets per limit. With more users than that active on one
  replica it drops the least used buckets, and those users start again with a full one.
- Calls whose token has no `company` claim (an operator, the acceptance client) all share one
  company bucket, as the gateway puts every call without a key in one.
- An MCP session opens with a few calls (initialize, its notification, a tool list) before the first
  tool call, and a client's event stream is one call while it stays open: a user's burst should
  allow a client to start.

## Values

- `PLATFORM_DOMAIN`: the endpoint, the expected issuer and the expected audience.
- `PLATFORM_LIMITS_USER_REQUESTS`, `PLATFORM_LIMITS_USER_BURST`, `PLATFORM_LIMITS_COMPANY_REQUESTS`,
  `PLATFORM_LIMITS_COMPANY_BURST`: each replica's buckets, from the settings' `[limits]`. The
  shared windows come from the same settings, in the ratelimit module.
- `PLATFORM_LIMITS_MESSAGE_BYTES`: the largest MCP message. The gateway holds a request, and a
  tool answer sent as one JSON reply, in memory whole to read it: it refuses a larger request with
  413, and a larger answer fails with 500 and counts as that backend's failure. The settings allow
  no less than 1 MiB, so ordinary tool answers fit.

## Secrets

None.

## Profiles

- `local`: an Ingress on k3d's bundled Traefik for `mcp.<domain>`, serving the certificate
  `mcp-tls`. Workstations trust it once they trust the local CA (the certificates module's
  README).
- `cloud`: not yet; it comes with the cloud layer.

## Preview a workstation HTTP profile

Use a separate TOML file to plan a route for one shared MCP service. Save this example
as `workstation.toml` outside the checkout and substitute its path in the commands.

```toml
service = "warehouse-2"
gateway = 28400
backend = 28401
admin = 28402
metrics = 28403
readiness = 28404
```

```sh
python -m platformctl workstation /path/to/workstation.toml
```

The preview prints JSON. Clients would connect to `http://127.0.0.1:28400/warehouse-2/mcp`.
The gateway would forward requests to `http://127.0.0.1:28401/mcp`. The output also
lists the administration, metrics and readiness addresses. All addresses use IPv4
loopback. The command reads only the given profile. It does not open ports, load
client settings, start Docker or install a gateway.

Supply exactly the six fields above in a UTF-8 TOML file of at most 16 KiB.
Use a service name of 1 to 32 lowercase ASCII letters, digits or hyphens. Start
with a letter and end with a letter or digit. Choose five different integer
ports from 1024 to 65535. Omit credentials and host names.

The preview describes transport only. It does not configure sign-in, authorize
tools or tell you whether the ports are free on your workstation. The isolated
check below can exercise this route with a synthetic service.

## Switch a standalone client registration

Use `platformctl transport` to prepare a new client file for the
[workstation profile](#preview-a-workstation-http-profile). It does not discover
installed settings, launch a process or connect to a server. Work in a private
directory with a trusted, credential-free example. Keep the original file and
the receipt printed by the first command.

For the `warehouse-2` profile, save the following as `stdio.toml`.

```toml
[mcp_servers.warehouse-2]
command = "inventory"
args = ["serve", "--stdio"]
enabled_tools = ["lookup"]
default_tools_approval_mode = "prompt"

[mcp_servers.warehouse-2.tools.lookup]
approval_mode = "prompt"
```

From the checkout, use the paths to those files. In a POSIX shell you can
capture the receipt and prepare both files like this.

```sh
dir=/path/to/private-directory
receipt=$(python -m platformctl transport http "$dir/workstation.toml" "$dir/stdio.toml" --out "$dir/http.toml") &&
python -m platformctl transport stdio "$dir/workstation.toml" "$dir/stdio.toml" \
  --http "$dir/http.toml" --receipt "$receipt" --out "$dir/restored.toml"
```

The HTTP file replaces the process settings with the profile's client URL.
A client using stdio would launch its own process. Clients using the URL would
share the gateway route. A gateway and a compatible sign-in method must be
available separately. Review the endpoint, tool identities and approval behavior
in your client before adoption. The converter preserves supported settings in
the file. It cannot verify that a client recognizes or enforces them.

You can also use `.json` for all three client files with this input.

```json
{"mcpServers":{"warehouse-2":{"type":"stdio","command":"inventory","args":["serve","--stdio"]}}}
```

- Supply one registration whose name matches the service. Both formats take a
  nonempty command and optional string arguments. JSON also accepts an optional
  `"type":"stdio"` and emits `"type":"http"`. Keep environment variables, headers,
  credentials and unrelated settings out of these files.
- TOML can retain `enabled`, `required`, positive integer `startup_timeout_sec`
  and `tool_timeout_sec`, `enabled_tools`, `disabled_tools`, `default_tools_approval_mode`
  and each tool's `approval_mode` and positive integer `output_token_limit`.
  The maximum for these integer options is 2147483647.
  Approval modes are `auto`, `prompt`, `writes` and `approve`. Use distinct names
  within each tool list. Tool names can contain up to 128 ASCII letters, digits,
  dots, underscores or hyphens. Unsupported fields stop the conversion.
- Use UTF-8 client files up to 64 KiB, optionally with a byte order mark.
  The profile uses UTF-8 without a byte order mark. Choose new output names
  in an existing directory on a filesystem that supports hard links.
- The HTTP file is regenerated. The restore command checks a SHA-256 receipt
  covering the exact profile, original and generated bytes and compares the
  current HTTP file with the expected output. Even whitespace changes stop
  restoration. A receipt detects edits and does not establish trust in a file.
  Keep trusted copies and review changes before converting again.
- Restoration copies the original bytes, including comments and line endings.
  It does not restore ownership, timestamps or permissions. New files use
  owner-only permissions on POSIX and inherit directory permissions on Windows.
  Existing files are never replaced. If cleanup fails after a file is published,
  the command warns on stderr and still returns success. Keep the receipt and
  check for a leftover `.transport-` directory beside the new file.

## Run a supervised workstation gateway

The optional [workstation service](admin/workstation_service/) runs one IPv4 loopback gateway
and one local HTTP backend per route. It needs Python 3.11 or later and the matching amd64
[agentgateway v1.8.1 release binary](https://github.com/agentgateway/agentgateway/releases/tag/v1.8.1)
for Linux or Windows. Download the standalone binary separately. The installer checks the
platform-specific SHA-256 in [config.py](admin/workstation_service/config.py), checks the
installed copy and repeats the check before every gateway start. It never downloads an update.
The single-route preview and client transport commands above remain separate.

### Pick a state directory

Use a new private directory under an existing, trusted parent. Keep the service code,
Python interpreter and backend executables under operator control. **Never use a checkout or
a directory writable by agents for state.** An agent sandbox can have write access to its
workspace. Per-user application data can also fail the parent check when a packaged app has
a capability there. Use a separate location that passes the check. Do not loosen permissions
or move existing credentials into a failing directory.

- Windows requires local paths without reparse points. Only the user, SYSTEM and Administrators
  may own or access the state directory and its files. TrustedInstaller may also own directories
  above the state directory, including the drive root. This ownership exception grants no
  additional access rights. Ancestors must not allow another account
  to delete the directory or its children, change permissions or take ownership. An inherited
  grant that only applies to children is checked on the actual children. The directory creator
  uses a protected ACL. A drive owned by another principal can be refused even if the final
  directory is private.
- Linux requires ownership by the user or root, no symbolic links and no access by group
  or others on state and files. A writable ancestor must protect entries with the sticky
  bit. Use a private 0700 directory on a local filesystem. Both platforms refuse hard-linked
  files and nested directories. Keep the folder exclusively for this service.

All backends run as the same user. Run only trusted backend programs. Separate backend
tokens distinguish services on the wire. They cannot isolate mutually untrusted programs
running as that user.

### Install and operate

Create a separate UTF-8 TOML profile of at most 16 KiB. Replace the illustrative commands
with absolute executables and arguments, using TOML literal strings for Windows paths.
Use 1 to 32 services. Each name follows the preview rules. Windows also rejects reserved
device names such as `con` and `com1`. Every port must be distinct.
Commands are argument arrays with no shell. Keep credentials out of the profile and arguments.

```toml
gateway = 28400
admin = 28402
metrics = 28403
readiness = 28404

[[service]]
name = "inventory"
backend = 28401
command = ["/path/to/inventory-http"]

[[service]]
name = "catalog"
backend = 28405
command = ["/path/to/catalog-http"]
```

Each command must keep its own process listening on `WORKSTATION_HOST` (127.0.0.1) and
`WORKSTATION_PORT`, serve Streamable HTTP at `/mcp`, and require the bearer token read
from `WORKSTATION_TOKEN_FILE`. The process starts in the state directory with a small
environment. A launcher that delegates listening to another process fails the ownership
check. Return response headers promptly for quiet streams. Once the stream begins, the
gateway sends SSE comments every five seconds. Backend comments do not reach the client.

Run these commands from a trusted copy of the repository. Substitute absolute paths for
`STATE`, `PROFILE`, `BINARY` and `DESTINATION`. Run the supervisor in its own terminal.

```sh
python -m modules.gateway.admin.workstation_service install STATE PROFILE BINARY
python -m modules.gateway.admin.workstation_service serve STATE
```

Use another terminal to inspect or control the running instance.

```sh
python -m modules.gateway.admin.workstation_service status STATE
python -m modules.gateway.admin.workstation_service restart STATE inventory
python -m modules.gateway.admin.workstation_service stop STATE
```

Configure clients to read the bearer key from `STATE/client.key` through their private
credential mechanism. The example endpoints are `http://127.0.0.1:28400/inventory/mcp`
and `http://127.0.0.1:28400/catalog/mcp`. The generated gateway file holds a digest of
the client key and references to separate backend token files. Keep the entire folder
private, including the copied profile, executable, lifecycle log and process status.
Never paste key contents into a command or log.

The supervisor checks listener ownership every quarter second. A conflicting or missing
backend listener stops the gateway while the other backend processes stay up. Existing
sessions may disconnect. The check is periodic, so there is a detection interval. A backend
that has been seen listening and exits with code 0 after running for at least 10 seconds
restarts on the next check without counting a failure. Windows uses the process creation
and exit times. Linux counts only time confirmed alive by the process group leader,
so an exit near the threshold can still incur a delay. Other exits back off from one second
to a minute. A healthy listener resets the delay after 30 seconds.
Windows puts the foreground supervisor and its children in a kill-on-close job. Linux
uses one process group per worker with a pipe tied to the supervisor. Control commands
check state permissions before reading status. They ask the running supervisor to stop
or restart its own children. They never signal process IDs taken from disk. Only one stop
or restart request can run at a time. If another is pending, check status and try again
after it finishes. Status remains available during recovery. Wait for the stop command
to complete before migrating the installation.

Use the controller from the same installation as the supervisor. A new controller
refuses a restart before sending it if the supervisor cannot acknowledge individual
requests. A newer supervisor still accepts older restart requests without an ID.

### Start at logon and migrate

Run `python -m modules.gateway.admin.workstation_service logon STATE` to render the
startup entry. Registration is an explicit operator action. Keep the trusted copy of
the service at its current path after registration.

- Linux with a user systemd instance: save the output as
  `~/.config/systemd/user/workstation-gateway.service`. After a successful foreground
  trial, stop it, run `systemctl --user daemon-reload` and then
  `systemctl --user enable --now workstation-gateway.service`. Use
  `systemctl --user disable --now workstation-gateway.service` before moving the state.
- Windows: in Task Scheduler create a task for the current user at that user's logon.
  Run only while that user is logged on, without elevation. Set the program and arguments
  to the two values in the JSON output, decoding JSON escaping first. Disable the task
  before moving state.

At the next sign-in, check `status` and make a read-only call to each service. To move
a stopped installation, disable the old startup entry, run `stop` and then run
`python -m modules.gateway.admin.workstation_service migrate STATE DESTINATION`.
Migration requires a separate empty destination. It copies and validates the installation
with the same client and backend keys before removing the old state. If the command reports
that the verified destination is ready but cleanup is incomplete, use the new installation.
Keep the old startup entry disabled and inspect the old directory for remaining private
files before removing it. Regenerate the logon
entry, update the client's key-file location and check both routes again.

### Exercise the service with synthetic data

Run `python -IB modules/gateway/tests/workstation_service.py BINARY PRIVATE_PARENT`
on each operating system. Supply a dedicated private parent outside the checkout.
Use a new directory or an empty private directory with inheritable permissions on Windows.
The trial leaves this parent in place after removing its temporary files. The
trial creates temporary state and two synthetic HTTP services on ephemeral loopback
ports. It checks refusal without credentials, foreign Host and Origin handling, two
sessions per service, read-only calls, idle streams, occupied ports, clean exits, crash recovery,
targeted restart, stop, migration and shutdown after supervisor exit. It renders a
logon command without registering it. Real sign-in remains a separate operator check.

## Check a workstation gateway in isolation

Run this check from the checkout root with Python 3.11 or later and a **local** Docker
engine for Linux amd64. It exercises a standalone gateway with a synthetic read-only
inventory tool. It needs no cluster, installed MCP server, client configuration,
model or sign-in. It uses two pinned images. If necessary, fetch them first.

```sh
docker pull cr.agentgateway.dev/agentgateway:v1.8.1@sha256:d6298255637ec9712b02287d7eb097dc419dd2093b0946567714b51838b9b695
docker pull docker.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
python modules/gateway/tests/workstation.py
```

To check the profile above, run `python modules/gateway/tests/workstation.py /path/to/workstation.toml`
instead. This changes only the route name and five ports inside the isolated network.
The fixture still provides the inventory tool. It never contacts an installed service.

[The runner](tests/workstation.py) uses cached images only. It starts the gateway with
networking disabled and shares that network namespace with a non-root
[Python fixture](tests/workstation_probe.py). The two containers use read-only root
filesystems and publish no ports. Both clients, the tool server, and the gateway's
data, administration, metrics and readiness listeners are confined to loopback.
The gateway receives a digest of a random per-run value. The clients receive the
value through standard input. The fixture checks that the backend receives no
Authorization header.

Both clients initialize independent Streamable HTTP sessions at the selected route
(`/inventory/mcp` by default) before either calls a tool. Each must see the exact read-only `lookup` tool. One
asks for blue inventory and the other for green. The single backend must observe
those two calls in order, and both replies must identify that same backend instance.
Success prints a summary after cleanup and exits with 0. Missing images, Docker
errors, an unexpected listener, an incomplete exchange or a cleanup error fail
the check. If Docker becomes unavailable during cleanup, check for containers
with the `workstation-check` label after the engine recovers.

This is an isolated transport check. It uses synthetic clients and a disposable
authorization value. It does not install a workstation service, modify client
registrations or test the cluster's identity and permissions. The cluster acceptance
procedure follows separately.

## Tests

[tests/acceptance.py](tests/acceptance.py) checks a running platform with the `identity`, `gateway`
and `mcp-test` modules from the outside, like a client: what it must let through and what it must
refuse (no token, a token without the gateway's audience, a broken signature, `alg: none`, an expired
token), the discovery and sign-in metadata, PKCE and the redirect rules, and the limits: a body
larger than `message_bytes` is refused with 413, and one user's calls past the limit and burst get
the rate-limit error with a retry time, then are served again once that time has passed, and
those calls are counted in the shared count.

- Each refusal is made with a token that has exactly the fault it names (the audience is checked
  missing, the expired token is served before the wait), and is followed by a good call that must
  be served, so an outage cannot pass as a refusal.
- A call counts as served only with HTTP 200 and a JSON-RPC result; a tool call only when the tool
  reports no error.
- The limits check spends the acceptance client's own allowance for up to a minute. Its token has
  no `company`, so it shares a company bucket with operators' tokens; the user limit, smaller than
  the company's, stops it first. It sends one call at a time for up to 130 seconds (two windows), so
  it trips a limit only when those calls come faster than `user_requests_per_second` +
  `user_burst` / 60 a second; with a higher limit it reports no refusal. It says whether a
  replica's bucket or the shared count refused (by the refusal's `limit`), and waits the retry time
  the gateway gave (at most a minute) before the call that must be served. It reads `user_requests_per_second`, `user_burst` and `message_bytes`
  from `--user-requests`, `--user-burst` and `--message-bytes`, else `[limits]` in
  `config/platform.local.toml`.
- The registration probe uses a redirect URI no client may have, so even an open registration
  would leave no client behind.
- Tools marked for approval (decision 0021): the test server's `get-env` stays listed and is
  refused to the acceptance client, whose tokens carry no `auth_time`, while `echo` is still
  served. With `APPROVAL_COMPANY`, `APPROVAL_USERNAME` and `APPROVAL_PASSWORD` set for a test user
  at a linked company, it also signs that user in as a client would (`kc_idp_hint`, `prompt=login`,
  PKCE), checks that `get-env` is served with the fresh token, and signs in again to check that
  the company asks again and `auth_time` is renewed. Without them that check is reported as not
  run. The password is read from the environment only and never printed.
  For a company on a separate Keycloak realm, pass its exact HTTPS realm URL
  with `--company-issuer`. Otherwise the smoke check expects the company alias
  as a realm on the platform identity host.

  [Decision 0022](../../docs/decisions/0022-request-a-new-login-for-approval.md) explains why
  the client sends the prompt alone. A zero-second age limit can reject a fresh sign-in
  while the reply travels back to the broker. The gateway still checks `auth_time`.

  For full approval acceptance, supply the three test-user settings and both
  `--company-issuer https://login.example.invalid/realms/partner` and
  `--approval-window 300`. Substitute the test company's actual issuer and the
  installed `approval.max_age` in seconds (60 to 3600). Use a test realm whose
  refresh lifetime exceeds that window. The check requests a second sign-in
  immediately and requires another prompt at the company. It waits just beyond
  the approval window, then requires a newly issued access token with the second
  sign-in's original `auth_time`, a specific approval refusal and a successful
  `echo`. Missing required inputs stop the
  full run. A shorter smoke check can report skipped steps.

The smoke check needs Python 3.11+ and nothing else, changes
nothing, and takes about 90 seconds (it waits for a token to expire):

```sh
kubectl -n ratelimit port-forward deployment/ratelimit 8080:8080   # in another terminal
MCP_SMOKE_SECRET="$(kubectl -n keycloak get secret keycloak-admin \
  -o jsonpath='{.data.smoke-client-secret}' | base64 -d)" \
  python modules/gateway/tests/acceptance.py
```

The port-forward lets the check ask the ratelimit module's service how much of the acceptance
client's shared count is left, before and after one served call: a drop of two (the call and the
second question) means the gateway charged it. A window that turns in between is asked again. `--ratelimit-url` or `RATELIMIT_URL` changes the address.

The domain comes from `--domain`, `PLATFORM_DOMAIN` or `cluster.domain` in
`config/platform.local.toml`. `CA_FILE` adds a CA bundle when your local certificate authority is
not in Python's default store; `MCP_URL` and `AUTH_URL` override the derived addresses.
