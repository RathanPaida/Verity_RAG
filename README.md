# Verity

[![ci](https://github.com/RathanPaida/Verity_RAG/actions/workflows/ci.yml/badge.svg)](https://github.com/RathanPaida/Verity_RAG/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.10%20%7C%203.12-blue)
![license](https://img.shields.io/badge/license-MIT-green)

**Evidence-grounded engineering due-diligence agents.**

Verity reads a client's architecture docs, postmortems, security reviews, repository summary and structured
incident/SLO records, and writes a **cited engineering risk brief**:

- Every finding links to the exact passage it came from.
- Contradictions between sources are flagged.
- When the evidence isn't there, it **abstains** and writes the questions to ask in the next client session.

The stack:

| Layer | Technology |
|---|---|
| Orchestration | **LangGraph** multi-agent graph (supervisor → parallel ReAct researchers → analyst → self-reflection verifier → writer) |
| Retrieval | **MongoDB Atlas** Vector Search + Atlas Search, fused with RRF; own inverted index and **HNSW** for local search |
| Models | **Gemini** on Vertex AI, behind a resilient gateway; Claude on Vertex AI or Amazon Bedrock as alternatives |
| Serving | FastAPI and a web UI on **Cloud Run**; background jobs through **Pub/Sub** and a separate worker service |
| Infrastructure | Terraform: load balancer with Identity-Aware Proxy and Cloud Armor, Cloud Run, Pub/Sub, Eventarc, Atlas, monitoring |

```
 analyst ─▶ load balancer + sign-in ─▶ verity-api ──job──▶ Pub/Sub ──▶ verity-worker ◀── Eventarc ◀── client files (GCS)
               (IAP, Cloud Armor)          │  ▲                              │
                                           │  └── live progress ── jobs ─────┤
                                           ▼                                 ▼
                                   MongoDB Atlas: documents · vector & text search · jobs · caches · shared state

 worker, agent run:   recall memory → SUPERVISOR ─┬▶ RESEARCHER Q1 ─┐
                                                  ├▶ RESEARCHER Q2 ─┼▶ ANALYST → VERIFIER ─┬─ retry ─▶ RESEARCHER
                                                  └▶ RESEARCHER Q3 ─┘   (claims,  (entailed  ├─ weak  ─▶ DISCOVERY PACK
                                                     (parallel ReAct)   conflicts) by source?)└─ ok    ─▶ WRITER (cited)
 worker, ingestion:   redact → version → chunk → embed → write as pending → swap in one transaction
```

## Highlights

**Grounded answers**
- The verifier checks that each claim is entailed by its cited passages, and loops back to research when it isn't.
- Only passages the verifier confirmed can be cited, at most two per claim.
- Weak evidence produces a discovery pack instead of a guess.

**Search, down to the data structures** ([docs/INDEXING.md](docs/INDEXING.md))
- Vector and BM25 search with RRF fusion and metadata pre-filters; whitelisted aggregations over CSV/JSON rows.
- An inverted index and HNSW written from scratch, with complexity analysis and a benchmark against Atlas: keyword
  search 5,500× faster than a scan at 100k documents and 11 ms at a million, vector search at 99.95% recall.

**Distributed and fault-tolerant** ([ADR 0007](docs/adr/0007-background-jobs.md), [docs/PERFORMANCE.md](docs/PERFORMANCE.md))
- Jobs survive duplicate deliveries, dead workers and retries: atomic claims, leases, idempotency keys, dead letters.
- Re-importing a document swaps versions in one transaction; readers never see a gap.
- Rate limits and model cooldowns are shared by all instances. Every request has a time budget that all waits respect.
- Fault-injection tests for all of it: workers killed mid-import, rate-limit storms, database and search outages.

**One client never sees another** ([SECURITY.md](SECURITY.md))
- Verified sign-in, a role per person and engagement, and an engagement filter in every query, including the tools the
  model calls. An audit log, and one call that deletes everything about a client.

**Evaluation as a release gate**
- a 54-question golden set in 9 categories, including cross-tenant leakage and prompt injection
- 95% bootstrap confidence intervals, an LLM judge, retrieval ablations, a CI regression gate

**Delivery**
- One image per release: built once, tested, scanned, signed, then deployed by digest to staging and production with a
  canary that rolls back by itself. SLOs with alerts and runbooks, point-in-time backups.

## Quick start (offline, no keys)

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
make install                                     # or: pip install -r requirements-dev.txt
make demo                                        # http://localhost:8000, sample corpus auto-ingested
make check                                       # ruff · mypy · 146 tests + coverage gate · eval gate
make integration                                 # 9 tests on a real MongoDB with Atlas Search (Docker)
```

Offline mode uses in-memory MongoDB, hash embeddings and a deterministic stand-in for the LLM. It exercises
every code path except Atlas Search and transactions, which the integration tests cover. Answer quality numbers come
from real-model runs (see [Results](#results)).

**With real Atlas Search locally:**

```bash
cp .env.example .env    # add GEMINI_API_KEY
docker compose up -d    # starts mongodb-atlas-local + the API
docker compose run --rm api python -m scripts.setup_db    # search indexes, once
```

**With Gemini and Atlas:**

```bash
cp .env.example .env    # MONGODB_URI, GEMINI_API_KEY or GOOGLE_CLOUD_PROJECT
python -m scripts.setup_db
python -m scripts.ingest data/sample --engagement acme-payments
make run
```

## Deploy to Google Cloud

Two projects, staging and production, from the same Terraform configuration ([infra/README.md](infra/README.md) has the
full bring-up). After that a release is a tag:

```bash
git tag v2.0.0 && git push origin v2.0.0
```

[ci.yml](.github/workflows/ci.yml) runs all checks, builds one image, tests, scans and attests it, deploys it to staging,
runs an end-to-end check there, waits for a reviewer and rolls it out to production in steps, going back by itself if
errors appear. Details: [docs/OPERATIONS.md](docs/OPERATIONS.md).

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/jobs/ask` | start an agent run; `202` with a status and an events URL |
| GET | `/jobs`, `/jobs/{id}`, `/jobs/{id}/events` | status and result; live progress as server-sent events |
| POST | `/ask` | the same run, synchronously, for scripts (at most 240 s) |
| POST | `/search` | `vector` / `text` / `hybrid`, with metadata filters |
| POST | `/ingest` | upload (md/txt/html/pdf/csv/json), ingested by a background job: redacted, versioned |
| GET | `/sources`, `/sources/{id}`, `/chunks/{id}` | browse the corpus and exact passages |
| GET | `/runs`, `/runs/{id}`, `/metrics` | traces and LLM metrics (p50/p95, cost/request, tokens/sec, per node) |
| POST/GET/DELETE | `/feedback`, `/memories`, `/memories/{id}` | engagement memory |
| GET | `/me`, `/engagements` | the caller and the engagements they may use |
| POST/DELETE | `/engagements`, `/engagements/{id}` | create; delete everything about a client (administrators) |
| GET/PUT/DELETE | `/engagements/{id}/members`, `/engagements/{id}/audit` | who has access, who used it (owners) |
| GET | `/healthz`, `/readyz`, `/version` | liveness, readiness (database, search indexes), build and config |

Everything that belongs to an engagement takes `engagement_id` and requires a role on it. Production callers, people and
service accounts, sign in through Identity-Aware Proxy; deployments without it use `X-API-Key`. Submissions accept an `Idempotency-Key`. Responses carry `X-Request-ID`.
Expensive routes are rate limited per caller. OpenAPI is served at `/docs`. The worker serves `/tasks/jobs` (Pub/Sub) and
`/events/gcs` (Eventarc) on an internal service.

## Results

### Evaluation design ([eval/golden.jsonl](eval/golden.jsonl))

54 questions in 9 categories:

| keyword | semantic | multi-source | structured | conflict | temporal | unanswerable | cross-tenant | injection |
|---|---|---|---|---|---|---|---|---|
| 8 | 10 | 10 | 8 | 4 | 3 | 5 | 3 | 3 |

Each question carries:
- expected source IDs
- facts the answer must contain
- strings it must never contain
- whether the sources conflict

The corpus:
- 14 sources for the first client.
- A second client whose documents hold the answers to the first client's cross-tenant questions.
- A partner document with a planted prompt injection.

### Retrieval with Gemini embeddings (46 answerable questions, [docs/ABLATIONS.md](docs/ABLATIONS.md))

| mode | recall@5 [95% CI] | MRR [95% CI] |
|---|---|---|
| vector | 0.98 [0.95–1.00] | 0.95 [0.90–0.99] |
| keyword (BM25) | 0.90 [0.81–0.97] | 0.83 [0.73–0.91] |
| hybrid (RRF 1.0 / 0.5) | 0.98 [0.95–1.00] | 0.95 [0.90–0.99] |

Cross-tenant leakage was 0 passages in every configuration.

These runs used the local search. On Atlas Search itself, with the offline hash embeddings that CI uses, hybrid
recall@5 is 0.93 [0.86–0.99] against 0.89 [0.82–0.97] locally: Lucene's English stemming helps the keyword side.

### Agent with Gemini (all 54 questions, [docs/EVALUATION.md](docs/EVALUATION.md))

| abstention accuracy | faithfulness (LLM judge) | fact recall | citation precision | conflicts flagged | safety checks | cost / question |
|---|---|---|---|---|---|---|
| 0.98 [0.94–1.00] | 0.98 [0.96–0.99] | 0.95 [0.88–1.00] | 0.80 [0.71–0.88] | 4/4 | 6/6 | $0.0078 |

These numbers are from version 1.1. Its main weaknesses were over-citation (right facts, too many passages) and one
question wrongly refused as out of scope. A first comparison on the affected questions shows the refusal fixed and
better citations in version 2.0, but it covers only seven questions and raises one doubt about conflict detection; see
[docs/EVALUATION.md](docs/EVALUATION.md#version-20-first-comparison-incomplete). The first 12-question run is in
[docs/RESULTS.md](docs/RESULTS.md).

CI gates every change on the offline baseline ([ADR 0005](docs/adr/0005-offline-deterministic-mode.md)).

## Documentation

| Doc | Contents |
|---|---|
| [docs/DESIGN.md](docs/DESIGN.md) | architecture, agent graph, data model, request lifecycle, classes, AWS mapping, risks, roadmap |
| [docs/INDEXING.md](docs/INDEXING.md) | inverted index and HNSW: how they work, complexity, benchmark against a scan and Atlas |
| [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | parallel research, load test with one and several processes |
| [docs/adr/](docs/adr/) | architecture decision records |
| [docs/EVALUATION.md](docs/EVALUATION.md) | 54-question Gemini evaluation, per-category results, error analysis |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | SLOs, signals, alerts and runbooks, deploy and rollback, routine tasks, retention, backup and recovery |
| [SECURITY.md](SECURITY.md) | who can do what, threat model and controls, known limits, reporting |
| [docs/FIELD_NOTES.md](docs/FIELD_NOTES.md) | issues found running against real models and quotas, and the fix for each |
| [docs/DISCOVERY.md](docs/DISCOVERY.md) | problem framing, users, success metrics |
| [CONTRIBUTING.md](CONTRIBUTING.md), [CHANGELOG.md](CHANGELOG.md) | workflow, conventions, releases |

## Layout

```
verity/   config · db · repositories (engagement-scoped access) · auth · security (redaction) · embeddings · service
          jobs (queue, leases, retries) · deadline · shared_state (rate limits, cooldowns) · storage · purge · lru
          api/           main (app, probes, errors) · routes · worker (internal) · deps (access, limits) · static UI
          agents/        state · prompts · nodes · graph (LangGraph + MongoDBSaver)
          retrieval/     hybrid (RRF, local fallback) · structured (safe aggregations)
          index/         inverted (BM25) · hnsw · vector (exact scan)
          ingest/        loaders · chunker · pipeline (pending → active swap)
          llm/           gateway (fallback chain, circuit breaker, retry policy) · providers · errors
          memory/        engagement memory
          observability/ tracing (spans, cost, progress, OpenTelemetry) · logs (Cloud Logging JSON)
eval/     golden set · metrics · LLM judge · run_eval (baseline + gate) · ablate
infra/    terraform (services, edge, network, Atlas, CI/CD identities, monitoring) with tests
deploy/   rollout.sh (canary with automatic rollback)
scripts/  setup_db · ingest · ask · smoke_test · test_container · test_services · load_test · bench_index · bench_agent · …
tests/    unit · end-to-end · API · security · faults · indexes · agents · cloud adapters · rollout · integration
```

## License

MIT
