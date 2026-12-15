# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [2.0.0] - 2026-12-15

Security fixes, background jobs and a production architecture that people can reach. The API changed, see *Breaking*.

### Security
- **The agent could read another client's passages.** `expand_context` looked up any chunk ID the model produced, without
  an engagement filter; a prompt-injected document could have used that. Now scoped, and limited to chunks the run has
  already retrieved
- **PII in CSV/JSON rows was stored and embedded unredacted.** Every value is redacted now. Run
  `python -m scripts.redact_stored_rows` once to clean what 1.x stored
- **Access per engagement.** Verified sign-in through Identity-Aware Proxy, scoped API keys stored as hashes, roles per
  person and engagement, audit log. Lookups by ID no longer cross engagements, including superseding a memory
- Importing `gs://bucket/acme` also read `acme-other/…`
- Deleting a client now reaches agent checkpoints, evaluation runs, cached vectors and old object versions
- CI credentials work only for release tags, deploying only after the environment's reviewers approved

### Added
- Background jobs for agent runs, ingestion and deletion: Pub/Sub, a separate worker service, leases, idempotency keys,
  retries, dead letters, live progress in the UI
- `verity/index`: inverted index (BM25) and HNSW from scratch, with a benchmark against a scan and Atlas
- Sub-questions are researched in parallel (2.2 times faster with four of them, at simulated model latency)
- A time budget per request that every wait and model call respects
- Rate limits and model cooldowns shared by all instances. A model whose daily quota is used up is left alone instead of
  being asked again every minute
- Claude on Amazon Bedrock and `s3://` sources (`pip install verity[aws]`)
- Fault-injection, security, index, cloud-adapter and rollout tests; integration tests on a real MongoDB with Atlas
  Search; API and worker as separate containers with the Pub/Sub emulator, including a worker killed mid-job. Coverage
  86% (was 78%)
- Terraform: load balancer with IAP and Cloud Armor, static egress address, Atlas with point-in-time backups, staging,
  queue and outage alerts, tests
- Delivery: one image built, tested, scanned, attested and deployed by digest; canary with automatic rollback
- Locked dependencies with hashes; backup and disaster-recovery runbook

### Changed
- Briefs cite only passages the verifier confirmed, at most two per claim
- "Out of scope" verdicts are checked against the corpus
- Production answers 503 when Atlas Search is missing instead of scanning the collection, and is not ready without it
- The LLM gateway is split into `ModelGateway`, `Provider`, `CircuitBreaker` and `RetryPolicy`
- Claude on Vertex AI uses the `global` endpoint (`CLAUDE_VERTEX_REGION`); current models are not served in single regions

### Fixed
- A crash during re-import removed the document from search. Versions are now swapped in one transaction
- A model that accepted a request and never answered could block a run for many minutes, because the SDK repeated the call
  with the full timeout each time. Only the gateway retries now; agent steps time out after 45 s and move to the next model
- Simultaneous imports of one file created several versions, and a slow older import could replace a newer one
- The embedding cache grew without limit in the memory of Cloud Run instances
- The container exited with status 0 when its configuration was invalid and it ran several processes
- The container smoke test in CI used a library that is not in the image

### Breaking
- `POST /ingest` returns `202` and a job instead of the results
- `/runs/{id}` and `DELETE /memories/{id}` need `engagement_id`
- `user_id` in request bodies is ignored; it comes from the credentials
- `POST /eval` does not exist in production (use the `verity-eval` job)
- Production needs `VERITY_ROLE`, `PUBSUB_TOPIC` and other new settings; it refuses to start without them
- `deploy/deploy.sh` is gone; it deployed the old single service

## [1.1.1] - 2026-11-22

### Added
- Full 54-question evaluation with Gemini and an error analysis (`docs/EVALUATION.md`)

### Fixed
- CI container job: removed the third-party image-scanner action. Its pinned tag did not resolve, and the
  vendor published a critical supply-chain advisory (March 2026). Image CVEs are covered by Dependabot base-image
  updates for now
- Secret scan: reviewed allow-list (`.gitleaks.toml`) for the fake credentials used as redaction test fixtures.
  No real secrets were found in the history
- Dependabot: one grouped PR per ecosystem per month, lower-bound-only bumps disabled, major versions ignored

## [1.1.0] - 2026-11-22

### Added
- Structured JSON logging in Cloud Logging format, correlated by request ID and trace ID
- Request-context middleware: `X-Request-ID`, access log, security headers (CSP, HSTS, nosniff, frame-deny)
- Per-client token-bucket rate limiting with `Retry-After`
- `/healthz` (liveness), `/readyz` (readiness, MongoDB ping) and `/version`
- Startup configuration validation: `ENV=production` refuses unsafe settings
- `GEMINI_BACKEND=auto|vertex|api`
- MongoDB connection-pool and timeout settings
- Graceful shutdown
- Terraform for GCP:
  - Cloud Run service and job, Artifact Registry, Secret Manager, GCS, Eventarc
  - Workload Identity Federation
  - alert policies and a billing budget
- CI/CD:
  - lint and type-check jobs; a test matrix with a coverage gate; the eval gate with a report artifact
  - pip-audit, gitleaks, a container build with smoke test, Terraform validation
- Tag-driven deploy: a revision with no traffic, then a smoke test, then the traffic shift
- Multi-stage non-root container with a HEALTHCHECK
- docker-compose with `mongodb-atlas-local`
- Docs: design doc, ADRs, operations runbook with SLOs, security policy, contributing guide
- `pyproject.toml`, ruff, mypy, pre-commit, Makefile
- 18 new tests, covering the gateway fallback and circuit breaker, rate limiting, probes and redaction

### Changed
- LLM errors return a stable 502 body with a request ID, and unhandled errors never expose internals

## [1.0.0] - 2026-11-21

### Added
- 54-question golden set in 9 categories, including cross-tenant leakage and prompt-injection cases, plus a
  second-tenant corpus
- 95% bootstrap confidence intervals and per-category metrics
- Retrieval ablations (`eval/ablate.py`)
- Persistent content-addressed embedding cache
- Resumable agent evaluation

### Fixed
- Source and chunk IDs are now scoped per engagement. Identically named files from two clients used to collide.

## [0.9.0] - 2026-11-20

### Added
- LangGraph multi-agent workflow:
  - supervisor with hierarchical delegation
  - ReAct researcher
  - analyst
  - self-reflection verifier with a retry edge
  - writer, or a discovery pack when the evidence is missing
- Hybrid retrieval (Atlas `$vectorSearch` + `$search` with RRF), metadata filters and safe aggregations over
  structured records
- Ingestion for md, txt, html, pdf, csv and json: versioning, redaction, heading-aware chunking, and GCS with
  Eventarc
- Engagement memory: TTL, supersede, forget
- Semantic answer cache invalidated by a corpus fingerprint
- Tracing with per-node latency, tokens, tokens/sec and cost; OpenTelemetry export to Cloud Trace
- LLM gateway:
  - Gemini on Vertex AI or the Gemini API, plus Claude on Vertex AI
  - fallback chain and circuit breaker
- FastAPI service and web UI
- Evaluation harness with an LLM judge and a CI regression gate
- First real-model evaluation with Gemini
