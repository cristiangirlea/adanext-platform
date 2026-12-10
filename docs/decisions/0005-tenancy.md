# 0005: Companies, departments and teams

**Status:** Accepted

## Context

One platform serves many companies. Each company has its own departments and teams, its own
sign-in, its own administrators, and data that no other company may see.

## Decision

- **A company is a tenant** and the unit of isolation. Every token names exactly one company; a
  user who works for two companies has two accounts.
- **Departments and teams are nested groups** inside a company, as deep as it needs.
- **Each company may federate its own identity provider**, brokered by the platform's identity
  provider, which also serves companies without one. How a token is bound to its company is in
  0007.
- **Roles** (`viewer`, `member`, `admin`) are defined once for the platform and granted to a
  company, department, team or user. A grant applies to everything below it; an explicit deny wins.
- **Administration is delegated:** platform administrators manage companies; company
  administrators manage everything inside their own company and nothing outside it.
- **Limits, quotas, cost, audit and observability** are scoped by company and roll up from user to
  team to department to company. Metrics stop at company and team; users appear in logs, traces and
  audit (0006).
- **Suspension, offboarding and emergency access** follow 0009.
- Backends receive the company, the user and the user's resolved groups in the exchanged token
  (0004) and keep each company's data apart.

## Consequences

- The gateway's permission rules always include the company: a rule can never match across
  companies.
- Every audit record, log line, metric and trace carries the company, so each company sees only
  its own.
- A backend that cannot keep companies apart is installed once per company instead.
