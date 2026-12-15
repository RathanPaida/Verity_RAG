# Security

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **Report a vulnerability** (Security Advisories) on
this repository instead of opening a public issue. Include the request ID or a minimal reproduction. You will
get an acknowledgement within 3 business days.

## Who can do what

| Caller | Proves identity with | Sees |
|---|---|---|
| Person | Identity-Aware Proxy sign-in. The API verifies the signed assertion (ES256, audience, issuer, expiry) | engagements they are a member of |
| Script, production | a service account that signs in through Identity-Aware Proxy like a person | engagements the account is a member of |
| Script, staging or a deployment without a load balancer | API key, stored as a SHA-256 hash, bound to a user name, role and engagements | the engagements listed with the key |
| Administrator | `ADMIN_USERS` (IAP) or a key with role `admin` | everything; creates and deletes engagements |
| Pub/Sub, Eventarc | Google-signed OIDC token of the `verity-events` service account | internal worker routes only |

Roles per engagement: **viewer** reads, **analyst** also asks, uploads and edits memory, **owner** also manages members
and reads the audit log. Engagements someone may not see answer 404, like ones that do not exist.

## Threat model and controls

| Threat | Control | Where |
|---|---|---|
| Prompt injection in ingested documents ("ignore previous instructions…") | Retrieved text is delimited and declared as data. Tools are read-only, and their arguments are treated as untrusted: `expand_context` accepts only chunks the run already retrieved, the record tool only a whitelisted JSON spec, never raw MQL. Citations must be verified passages. Injection cases are in the golden set | `agents/`, `retrieval/structured.py`, `eval/golden.jsonl` (`inj*`) |
| Cross-client data leakage | Role check in every route **and** engagement filter in every query, including lookups by ID, agent tools, cache, checkpoints and memory. Tested for every route; leakage is measured by the eval | `auth.py`, `repositories.py`, `tests/test_security.py`, ADR 0006, ADR 0008 |
| Going around the sign-in | Only the load balancer can reach the API service. A forged or replayed IAP header fails signature or audience verification | `infra/terraform/edge.tf`, `auth.py` |
| Secrets or PII in client documents reaching embeddings or logs | Redaction (keys, tokens, connection strings, emails, card numbers, phone numbers) of document text and of every value in CSV/JSON rows, before chunking and embedding. Columns named like secrets are redacted whatever they contain. Off-the-record statements are never stored | `security.py`, `ingest/pipeline.py` |
| Unnoticed access | Audit log of reads and changes per person, without content; 400 days | `repositories.py` (`audit`) |
| Data left behind after an engagement | One purge for all collections, caches, agent checkpoints and raw files including old versions | `purge.py` |
| Abuse and cost exhaustion | Rate limit per person across all instances, per address at the edge. Agent step, retry and time budgets. Worker ceiling, billing alerts | `shared_state.py`, `deadline.py`, `edge.tf` |
| Malicious uploads | Extension allow-list, size, count and page limits. Parsing happens in the worker, which has no public address | `api/routes.py`, `ingest/loaders.py` |
| Error-message information leaks | Errors return a fixed text and a request ID. Tracebacks and host names only go to logs | `api/main.py`, `api/middleware.py` |
| Browser-side attacks on the UI | CSP (`script-src 'self'`, `frame-ancestors 'none'`), nosniff, frame-deny, HSTS over HTTPS. All rendered model text is HTML-escaped | `api/middleware.py`, `api/static/app.js` |
| Database open to the internet | Fixed egress address; it is the only entry on the Atlas access list | `network.tf`, `atlas.tf` |
| Supply chain | Dependencies locked with hashes, `pip-audit` of the locked versions, gitleaks, vulnerability scan of the released image, SBOM, signed build provenance that the deployment verifies, non-root image | `requirements.lock`, `.github/workflows` |
| Stolen CI credentials | No keys exist. Google accepts only tokens of `v*` tag runs of this repository; deploying also needs a job that passed the reviewers of the GitHub environment | `cicd.tf`, `github.tf` |

Known limits:
- Redaction is pattern-based. It finds credentials and contact data, not names or free-text personal information.
- The WAF rules at the edge run in preview mode, because security reviews quote attack strings. Enforce them after
  reading the preview hits.
- The UI keeps an API key in `localStorage` when keys are used for sign-in. Behind Identity-Aware Proxy it stores none.

## Secrets handling

- Secrets live only in Secret Manager and are injected as environment variables at revision start.
- They are never put in Terraform variables or state, never in images, and never in the repository
  (`.env` is git-ignored and checked by gitleaks).
- `ENV=production` refuses to start without authentication, with in-memory database, queue or counters, with offline
  model providers, or with public and internal routes in one service.
