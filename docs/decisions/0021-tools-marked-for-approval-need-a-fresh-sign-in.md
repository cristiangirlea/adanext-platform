# 0021: Tools marked for approval need a fresh sign-in

**Status:** Accepted.

## Context

Some tools change or delete things. A valid token shows that a user signed in at some point in the
token's session, which can be hours ago and on a device left open. For those tools the platform
wants a recent proof that the user is present: step-up authentication.

OpenID Connect has the parts for it. A client that sends `max_age=0` makes the identity provider
ask the user again, and the token's `auth_time` says when the user last actually signed in. RFC
9470 describes the same flow for protected resources. A refreshed token keeps the original
`auth_time`, and so does a sign-in that the identity provider answers from its own session.

The platform's users sign in at their company's identity provider through the `mcp` realm
(decision 0007). The realm answers `max_age=0` by asking the company again only if the link
passes `max_age` on; otherwise the company answers from its session and `auth_time` is renewed
without the user doing anything.

The pinned gateway runs MCP guardrails: per backend, a CEL condition over the call (`mcp.params`),
the token's claims (`jwt`) and the request's time can reject a method's request before it reaches
the server, with a fixed message. A condition that fails to evaluate rejects. The gateway sends no
RFC 9470 challenge of its own.

## Decision

- **Approval is a recent sign-in.** A call to a tool marked for approval is passed on only with a
  token whose `auth_time` plus `[approval] max_age` (seconds; 300 by default, 60 to 3600) is not
  before the time the gateway received the call. A token without `auth_time`, such as a service
  account's, never approves.
- **The realm carries `auth_time`.** The `basic` scope of the `mcp` realm maps it into access
  tokens, ID tokens and introspection. `companies.py prepare` adds the same mapper to an
  installed realm.
- **The company is asked again.** `companies.py link` sets the link to pass `max_age` on, `enable`
  refuses a link that does not, and `list` flags one.
- **A server's module marks its tools.** It adds an `AgentgatewayPolicy` on its backend with one
  guardrail on `tools/call`, at the request, that rejects a marked tool without a recent sign-in.
  The message tells the client to sign the user in again with `max_age=0` and call within the
  window. Marked tools stay listed, and other tools are unchanged.
- **The test server marks `get-env`**, so the gateway's acceptance check can show the refusal and,
  with a test user, the pass.

## Consequences

- A client gets the refusal as a tool error (or a JSON-RPC error) with that message, not an HTTP
  401 with a challenge. A client that does not read it cannot step up by itself; the user signs in
  again from the client.
- A company whose identity provider ignores `max_age` renews `auth_time` without asking. The
  platform cannot tell; choose such companies' tools with care.
- The window is one setting for the whole platform. A tool needing a shorter one needs its own
  processor with its own number.
- A marked tool is named in the condition. A server that renames a tool, or a catalog that
  prefixes names, needs the condition changed with it; until then the renamed tool is not marked.
- Confirmation by the user inside the client for each call, and approval by a second person, are
  not part of this decision; both need a component of the platform's own.
