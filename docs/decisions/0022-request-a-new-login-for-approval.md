# 0022: Request a new login for approval

**Status:** Accepted. Supersedes the client request in [0021](0021-tools-marked-for-approval-need-a-fresh-sign-in.md).

## Context

A linked company can complete a fresh sign-in and still have Keycloak reject its
response. With `max_age=0`, [Keycloak 26.8.2 checks the company's sign-in time](https://github.com/keycloak/keycloak/blob/26.8.2/services/src/main/java/org/keycloak/broker/oidc/OIDCIdentityProvider.java#L489-L505)
against the time it processes the response, in whole seconds. A callback that
crosses a second boundary can fail even when the user has just signed in.

## Decision

Ask for `prompt=login` alone on the authorization request for approval.
[OpenID Connect Core, section 3.1.2.1](https://openid.net/specs/openid-connect-core-1_0.html#AuthRequest)
specifies the equivalence to `max_age=0`. The broker passes the prompt to the
company. Verify that the company asks again in the same browser session and
that the new token carries a later `auth_time`.

## Consequences

The gateway still checks `auth_time` against the configured approval window.
Refreshing an access token cannot extend that window. Links still forward
`max_age` for existing clients. Test the two redirects separately. Clients
that keep sending `max_age=0` can still hit the timing problem.
A company must honor the prompt for a fresh sign-in to prove user presence.
