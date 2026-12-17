# Inspect model registrations offline

An operator can check who owns an application and where an approved model alias points before
using a configuration. Run these commands from the checkout with Python 3.11 or later.

```sh
python -m platformctl registry list config/registry.example.toml
python -m platformctl registry resolve config/registry.example.toml --company acme --application notes --environment test --alias summary
```

The [example](../config/registry.example.toml) uses synthetic names. The second command selects
provider `fixture` and deployment `summary-test`. Change `test` to `live` to select `summary-live`.
Requesting `draft` in `live` fails because only `test` approves it. There is no default environment,
fallback provider or wildcard match.

## Register an application

Copy the example to the ignored `config/registry.local.toml` and pass that path explicitly.
Keep credentials, endpoints and personal information out of this file. Use stable team and
technical owner identifiers. Protect the file and command output as an inventory of all companies.

Each `[[application]]` table registers one unique combination of `company`, `application` and
`environment`. All fields are required. The registry must contain at least one registration.

| Field | Meaning |
| --- | --- |
| `company` | Platform company alias of 1–40 lowercase letters, digits or hyphens, starting with a letter and ending with a letter or digit. The name `unknown` is reserved. |
| `application`, `environment` | Exact application and environment identifiers. |
| `team`, `technical_owner` | Accountable team and technical contact identifiers. |
| `data_classification` | One of `public`, `internal`, `confidential` or `restricted`. |
| `requests_per_minute`, `tokens_per_minute` | Positive integer budgets for this registration across all its aliases. |
| `allowed_aliases` | A nonempty array of distinct model alias identifiers. |
| `[application.routes.ALIAS]` | Exactly one table per approved alias with `provider` and `deployment` identifiers. Place it under the registration it belongs to. Quote an alias containing a dot, for example `[application.routes."summary.v2"]`. |

Identifiers are case-sensitive. Start with an ASCII letter or digit and use only ASCII letters,
digits, dots, underscores or hyphens. The stricter company rules above apply to company names.

## Propose a registration for review

Use `registry propose` when an application team requests model access and an operator
selects the destinations. It prints one complete TOML registration to standard output.
The command reads two files and makes no registry changes, provider calls or access grants.

1. The team copies the [request template](../config/request.example.toml) to
   `config/request.local.toml`. Fill in the company, application, environment, team,
   technical owner, classification and budgets. List each desired alias once under
   `requested_aliases`. Leave provider and deployment details to the operator.
2. The operator checks the request and prepares `config/routes.local.toml` from the
   [route template](../config/routes.example.toml). Repeat the exact company,
   application and environment. Supply a provider and deployment for every requested
   alias and no others. Quote dotted keys as in `[routes."summary.v2"]`.
3. Generate a candidate in a **new scratch file**. The example below uses only the
   synthetic templates. Run from the checkout root in a shell with UTF-8 output.
   Shell redirection can truncate an existing file even when the command fails.
   Never redirect to an input or active registry. Check the exit status before use.

```sh
python -m platformctl registry propose config/request.example.toml --routes config/routes.example.toml > config/candidate.local.toml
python -m platformctl registry list config/candidate.local.toml
python -m platformctl registry resolve config/candidate.local.toml --company acme --application guide --environment test --alias summary.v2
```

The example resolves to provider `fixture` and deployment `summary-v2-test`. The output
uses the registry's `allowed_aliases` field, sorted by identifier. The command validates
the assembled row and parses the generated TOML again before printing. For compatibility
with the local model quota counter, proposal budgets must be integers from 1 through
2^53 − 1. Check that the token budget leaves room for both input and the service's
output allowance.

The example demonstrates two distinct destinations for offline inspection. The
[local model service](../modules/gateway/README.md#run-a-local-model-service) currently
requires all bound aliases to share one provider and deployment. Use a single destination
if you intend to run the candidate on that service.

Treat the complete candidate as private operator material. Keep real inputs and
outputs in protected files. Git ignores `config/*.local.toml`. The files must contain
identifiers only where specified. Never put credentials or endpoints in them.

Review the exact candidate, including ownership, budget, classification, destinations
and environment. The command cannot authenticate who prepared either file, attest to
approval or check whether a deployment exists. Regenerating the candidate requires
another review. Append the reviewed block to a **copy** of the latest registry and
run `registry list` on that whole copy to catch duplicate scopes. Resolve each proposed
alias against the combined copy before accepting it through the operator's normal process.

A file or validation error exits with 1 and leaves standard output empty. Missing
required arguments or invalid command syntax exit with 2. Supply `--routes` exactly once.

## Read the result

The `list` and `resolve` commands validate the **entire file** before printing JSON. Unknown fields, duplicate
registrations, missing routes and routes for unapproved aliases invalidate the file.

- `list` prints a JSON array ordered by company, application and environment. Each entry includes
  ownership, classification, budgets and sorted aliases. It omits deployment details.
- `resolve` requires each selector exactly once. It returns one JSON object with the registration
  metadata, selected alias, provider and deployment. JSON object keys are sorted.
- Success exits with 0. An invalid file, unknown registration or unapproved alias exits with 1.
  Command syntax errors exit with 2. Errors go to stderr with no partial result on stdout.

These are local configuration queries. The caller supplies the selectors. The command does
not authenticate a caller, verify an owner's identity, contact a provider, generate responses,
enforce a budget or change a cluster. MCP tool access has its own
[group permission checks](../modules/gateway/README.md#check-group-permissions-locally).
