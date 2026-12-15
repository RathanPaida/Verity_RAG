# ADR 0008: Verified identity at the edge, access per engagement in the application

Status: accepted. Extends [ADR 0006](0006-tenant-isolation.md).

## Context
Isolation used to rest on filters in retrieval queries. One shared API key opened every engagement, lookups by ID
skipped the filter, and the `expand_context` tool accepted any chunk ID the model produced, so a prompt-injected
document could have pulled passages of another client into a brief.

## Decision
1. **Identity**: people sign in through Identity-Aware Proxy. The API verifies IAP's signed assertion itself instead
   of trusting a header, so a path around the proxy gains nothing. Service accounts sign in the same way. Deployments
   without the proxy (staging) use API keys, stored as SHA-256 hashes and bound to a user name and engagements.
2. **Access**: the `engagement_members` collection gives each person a role per engagement (viewer, analyst, owner).
   Every route checks it. "Not yours" and "does not exist" give the same 404: a client's name is confidential too.
3. **Repositories**: lookups by ID go through `verity/repositories.py`, where the engagement is a required argument
   and part of the query. The check in the route and the filter in the query fail independently.
4. **Tools treat model output as untrusted input**: `expand_context` only accepts chunks this run already retrieved.
5. **Audit**: who touched which engagement, when. Identifiers only, never content.

## Alternatives
- **A database per client**: strongest isolation, but search indexes, migrations and cost multiply with each client.
  Still the right step if a contract demands it; the repositories are the place to add it.
- **Roles in the identity provider's groups**: no new collection, but access changes would wait for IT tickets, and
  engagements start and end weekly.
