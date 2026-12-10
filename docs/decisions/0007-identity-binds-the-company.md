# 0007: The platform's identity provider binds every user to one company

**Status:** Accepted

## Context

Companies bring their own identity providers (0005), and all of them reach one gateway. If the
company were read from anything a user or a company's own provider controls (an email domain, a
profile attribute), one company could claim to be another.

## Decision

- **One issuer.** The platform's identity provider brokers every sign-in, including those
  federated to a company's own provider. The gateway trusts tokens from that one issuer only.
- **The company comes from the federation link.** A platform administrator links each company's
  identity provider to exactly one company. The broker sets the company claim from that link, or
  from the company a local account was created in. It is never set from an email domain, a
  user-editable attribute or a claim the company's provider sends.
- **A user is (issuer, subject).** Email addresses are contact details, never identity. Accounts
  are never linked automatically by email; linking is an explicit, audited step.
- **Company administrators** can manage their company's federation settings, but never the link
  that names the company.

## Consequences

- A compromised or misconfigured company provider can sign in its own users only, into its own
  company.
- Adding a company is a platform administrator's step: create the company, then link its provider.
- The gateway's issuer allowlist stays one entry long, however many companies join.
