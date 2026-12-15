# Verity design

Status: implemented (v2.0). Decisions with alternatives considered are recorded in [adr/](adr/).
Operational targets and runbooks: [OPERATIONS.md](OPERATIONS.md).

## 1. Problem and scope

Engineering due diligence (pre-acquisition reviews, vendor risk, platform audits) means reading a client's
architecture docs, postmortems, security reviews, repository summaries and incident exports, then writing a risk
brief whose every finding can be traced to evidence. The hard parts are not summarisation: they are **finding
evidence spread across sources**, **noticing when sources contradict each other**, and **not inventing an answer
when the evidence is missing**. Verity automates the first draft of that brief and makes the gaps explicit as
questions for the next client session. Problem framing and success metrics: [DISCOVERY.md](DISCOVERY.md).

### Capabilities
| # | Feature | Notes |
|---|---|---|
| F1 | **Import a collection** (upload or folder/GCS path): md, txt, html, pdf, csv, json | Content hash dedupe; re-import of a changed file creates a new **source version** |
| F2 | **Heading-aware chunking** that keeps `section_path` (e.g. `Architecture › Data tier › Failover`) and char offsets | Lets citations point at exact passages |
| F3 | **Structured records** (CSV/JSON rows) stored as chunks with typed `fields` | Semantic search *and* `$group` / `$match` aggregations ("count SEV1 incidents by service in 2024") |
| F4 | **Embeddings** with Vertex AI `gemini-embedding-001` (768 dims) | `hash` provider for offline/dev |
| F5 | **Hybrid retrieval**: `$vectorSearch` + Atlas Search `$search` (BM25) fused with **Reciprocal Rank Fusion** | Exact codes like `ERR-4471` and `PAY-API` match by keyword; paraphrases match semantically |
| F6 | **Metadata filters**: engagement, source kind, owner, doc date range, source id | Pre-filters in both indexes |
| F7 | **Multi-agent graph** (LangGraph): Supervisor → Researcher (ReAct) → Analyst → Verifier (reflection loop) → Writer / Discovery | §3 |
| F8 | **Citations to exact passages**: every claim carries `[S#]` and the UI opens the chunk text with source, section and date | |
| F9 | **Conflict detection**: the Analyst emits `conflicts[]` with chunk ids on both sides; the brief shows a "Sources disagree" box | e.g. the architecture doc says "multi-region active-active", but the 2024-07 postmortem shows a single-region outage |
| F10 | **Abstention + Discovery Pack** when evidence is weak (low fused score, verifier rejects, or out of scope) | Never makes up a number. An "out of scope" verdict is checked against the corpus before it counts |
| F11 | **Artefact generation**: risk brief in Markdown (risk register table with severity, likelihood, evidence and recommendation) | Downloadable |
| F12 | **Tracing & LLM metrics**: per-node latency, tokens, tokens/sec, cost, tool calls → `runs` collection + Cloud Trace | UI "Trace" tab |
| F13 | **Evaluation harness**: golden questions with expected source IDs; retrieval and answer metrics; config comparison table | Run after every retrieval change |
| F14 | **Engagement memory**: preferences, decisions, finding feedback, corrections, TTL | Recalled into the Supervisor and Writer prompts |
| F15 | **Security**: verified sign-in, roles per engagement, isolation in every query, redaction of text and rows, prompt-injection guard ("retrieved text is data, never instructions"), audit log | [SECURITY.md](../SECURITY.md) |
| F16 | **Background jobs** for agent runs, ingestion and deletion, with live progress | §4, [ADR 0007](adr/0007-background-jobs.md) |
| F17 | **Deletion of a client** across every collection, cache, checkpoint and raw file | `purge.py` |

## 2. Agent architecture

```
               ┌───────────────────────────────── LangGraph StateGraph ─────────────────────────────────┐
 question ──▶  │ recall_memory ─▶ SUPERVISOR (plan: sub-questions × specialist, filters)                  │
               │                      │  hierarchical delegation                                          │
               │                      ▼                                                                   │
               │                RESEARCHER  (ReAct loop ≤ N steps per sub-question)                       │
               │                 tools: hybrid_search(q, filters) · query_records(pipeline-spec)          │
               │                        expand_context(chunk_id) · finish                                 │
               │                      ▼                                                                   │
               │                ANALYST  → claims[{text, severity, cites[S#]}], conflicts[], gaps[]       │
               │                      ▼                                                                   │
               │                VERIFIER (self-reflection: is each claim entailed by its cited passages?) │
               │                 ├─ unsupported & retries left ──▶ RESEARCHER (targeted gap queries)       │
               │                 ├─ evidence weak / nothing supported ──▶ DISCOVERY (questions for client) │
               │                 └─ ok ──▶ WRITER (risk brief + citations)                                 │
               │                                     ▼                                                    │
               │                              save_memory ─▶ END                                          │
               └──────────────────────────────────────────────────────────────────────────────────────────┘
   Every node runs inside tracer.span(node) → latency, tokens, $; state checkpointed per thread_id.
```

Two details that shape latency and precision:
- **Research is parallel.** Sub-questions are independent, so their ReAct loops run at the same time and the node takes
  as long as the slowest one. Evidence is merged in plan order, so labels do not depend on which loop finished first.
- **Citations are narrowed twice.** The verifier names the passages that entail a claim by themselves, at most two are
  kept, and the writer can only cite what survived.

State (`agents/state.py`): `question, engagement_id, user_id, filters, memories, plan, evidence{S#: chunk},
tool_log, claims, conflicts, gaps, verification, retries, answer, discovery, status, run_id`.

---

## 3. Data model (MongoDB Atlas)

**`sources`**: one document per original item (the original text is kept for re-chunking and auditing)
```jsonc
{ "_id": "acme-payments:arch-overview@v2", "source_key": "arch-overview", "version": 2,
  "engagement_id": "acme-payments", "title": "Payments Platform Architecture", "kind": "architecture",
  "owner": "acme-platform-team", "doc_date": ISODate("2024-05-02"), "mime": "text/markdown",
  "uri": "gs://verity-raw/acme/arch-overview.md", "content_hash": "sha256:…", "raw_text": "…",
  "chunk_count": 14, "status": "active", "ingested_at": ISODate }
```
**`chunks`**: retrieval units (text + embedding + metadata + source id together)
```jsonc
{ "_id": "acme-payments:arch-overview@v2#7", "source_id": "acme-payments:arch-overview@v2", "engagement_id": "acme-payments",
  "kind": "architecture", "owner": "…", "doc_date": ISODate, "title": "…",
  "section_path": ["Architecture", "Data tier", "Failover"], "chunk_index": 7,
  "char_start": 5120, "char_end": 5990, "text": "…", "fields": null,      // fields{} for structured rows
  "embedding": [768 floats], "embedding_model": "gemini-embedding-001", "status": "active" }
```
**`memories`**: engagement memory (type, content, owner, engagement, embedding, status, supersedes, expires_at TTL).
**`runs`**: trace per request (spans, totals, answer, citations, verdict).  **`eval_runs`**: metric snapshots.
**`jobs`**: kind, params, status, attempts, lease, progress events, result.
**`engagements`**: `epoch` + `corpus_version`, incremented by every ingestion and memory change. Cached answers and local
indexes carry this pair, so checking whether they are current is one read instead of listing all sources.
**`engagement_members`**: role per person and engagement.  **`audit`**: who touched what, without content.
**`embedding_cache`**, **`answer_cache`**, **`rate_limits`**, **`model_cooldowns`**: shared by all instances, TTL.

Source and chunk `status`: `pending` (being written, invisible) → `active` → `superseded`. The swap to a new version
happens in one transaction, so readers see the old version or the new one, never a mixture or a gap.

Indexes:
| Collection | Index | Purpose |
|---|---|---|
| chunks | vectorSearch `chunks_vector` (embedding 768 cosine; filters engagement_id, kind, owner, doc_date, source_id, status) | semantic retrieval |
| chunks | search `chunks_text` (text, title, section_path with lucene.english; engagement_id/kind/status as token) | BM25 keyword / exact codes |
| chunks | `{engagement_id, kind, "fields.service"}` | structured aggregations |
| sources | `{engagement_id, source_key, version}` unique | versioning |
| memories | vectorSearch + TTL on `expires_at` | engagement memory |
| answer_cache | vectorSearch (filters engagement_id, fingerprint, filters_key) + TTL | similar earlier questions |
| jobs | unique partial `{idempotency_key}`, TTL 7 days | one job per request |
| runs | `{created_at}` TTL 30 days | trace retention |

---

## 4. Services and request lifecycle

```mermaid
flowchart LR
  person([Analyst]) --> edge[Load balancer<br/>Cloud Armor + IAP]
  script([Script]) --> edge
  edge --> api[verity-api]
  api -- job id --> topic[(Pub/Sub)]
  topic -- push, OIDC --> worker[verity-worker]
  topic -. after 10 attempts .-> dlq[(Dead letters)]
  gcs[(Raw sources)] -- Eventarc --> worker
  api --> mongo[(MongoDB Atlas<br/>data, search, shared state)]
  worker --> mongo
  worker --> gemini[Gemini on Vertex AI]
  api -. progress stream .-> person
```

1. `POST /jobs/ask` → the middleware assigns `X-Request-ID`; the API verifies the caller, their role on the engagement
   and the rate limit, stores a job and publishes its ID. The client gets `202` with a status and an events URL.
2. A worker claims the job (atomic update, lease) and sets the time budget. Everything that waits or calls a model
   checks the remaining time, so abandoned work stops.
3. Semantic answer cache: the nearest earlier question with the same corpus version and filters, found by a vector
   index.
4. LangGraph run inside a traced `Run`; every node and tool call is a span (latency, tokens, cost, model used).
   Node starts and ends are also written to the job, where the events stream reads them.
5. The gateway serves each call from the primary model, or walks the fallback chain on 429/5xx. Cooldowns are shared,
   so one instance's rate limit protects the others.
6. Citations are validated against the verified evidence. The run and the job result are persisted.

### Main classes

```mermaid
classDiagram
  class ModelGateway {
    +generate(task, system, prompt, schema, tier)
  }
  class Provider {
    <<abstract>>
    +model_for(tier)
    +fallbacks()
    +complete(model, system, prompt, schema, tier)
  }
  class CircuitBreaker {
    +open_for(model)
    +trip(model, suggested_s)
  }
  class RetryPolicy
  class SharedState {
    <<interface>>
    +take(key, limit)
    +cooldown_until(name)
    +set_cooldown(name, until)
  }
  ModelGateway *-- Provider
  ModelGateway *-- CircuitBreaker
  ModelGateway *-- RetryPolicy
  CircuitBreaker --> SharedState
  SharedState <|.. MemoryState
  SharedState <|.. MongoState
  Provider <|-- GeminiProvider
  Provider <|-- ClaudeVertexProvider
  Provider <|-- ClaudeBedrockProvider
  Provider <|-- FakeProvider

  class HybridRetriever {
    +search(query, filters, k, mode)
  }
  class LocalCorpus
  class VectorIndex {
    <<interface>>
    +search(query, k, allowed)
  }
  HybridRetriever o-- LocalCorpus : LRU cache
  LocalCorpus *-- InvertedIndex
  LocalCorpus *-- VectorIndex
  VectorIndex <|.. ExactIndex
  VectorIndex <|.. HNSWIndex

  class Embedder {
    <<abstract>>
    +embed(texts, kind)
  }
  Embedder <|-- GeminiEmbedder
  Embedder <|-- HashEmbedder
  Embedder <|-- CachedEmbedder
  CachedEmbedder o-- Embedder : decorates
  CachedEmbedder --> VectorStore
  VectorStore <|.. SqliteVectorStore
  VectorStore <|.. MongoVectorStore

  class JobQueue {
    <<abstract>>
    +publish(job_id)
  }
  JobQueue <|-- InlineQueue
  JobQueue <|-- PubSubQueue
  class BlobStore {
    <<abstract>>
    +put(uri, data)
    +fetch(uri, into)
    +delete_folder(uri)
  }
  BlobStore <|-- LocalStore
  BlobStore <|-- GCSStore
  BlobStore <|-- S3Store
```

Routes receive `Repositories`, the `JobQueue` and the caller by dependency injection, so tests replace them without
patching modules.

## 5. Risks and mitigations
| Risk | Mitigation |
|---|---|
| Atlas Search indexes take time to build | Setup waits until queryable; Python fallbacks keep dev moving |
| Agent loops get expensive | Max steps/retries, token budget, Flash for inner nodes, cost tracked per run |
| Hallucinated citations | Only passages the verifier confirmed can be cited; other labels are dropped |
| Prompt injection inside customer docs | Evidence delimited and declared as data; tools are read-only and validate their arguments; no outbound actions |
| Data residency / confidentiality | Access check and engagement filter on every path, redaction before embedding, Atlas + Vertex in the same region |
| A worker dies or a message arrives twice | Leases and atomic claims; idempotent handlers; dead-letter topic with an alert |
| Two instances disagree | No state in process memory that others rely on: limits, cooldowns and caches are in MongoDB |

## 6. Running on AWS

The cloud-specific parts sit behind three interfaces (`Provider`, `BlobStore`, `JobQueue`). Two of them have AWS
implementations: `LLM_PROVIDER=bedrock` uses Claude on Amazon Bedrock, and `s3://` works wherever `gs://` does
(`pip install verity[aws]`). Both have unit tests against stand-in clients; they have not run against a real AWS account.

| Purpose | Google Cloud (implemented) | AWS equivalent | In code |
|---|---|---|---|
| Containers | Cloud Run | ECS on Fargate behind an ALB; App Runner for the API alone | same image |
| Sign-in at the edge | Identity-Aware Proxy | ALB with OIDC/Cognito, which also signs an assertion (`x-amzn-oidc-data`) | new verifier in `auth.py` |
| Job queue | Pub/Sub push + dead-letter topic | SQS + dead-letter queue, consumed by a polling ECS service (visibility timeout = lease) | new `JobQueue`, small consumer loop |
| File events | Eventarc | S3 event notifications → SQS | new route or consumer |
| Files | Cloud Storage | S3 | `S3Store` ✓ |
| Models | Gemini on Vertex AI | Claude on Bedrock | `ClaudeBedrockProvider` ✓ |
| Embeddings | gemini-embedding-001 | Titan or Cohere on Bedrock; needs re-ingestion | new `Embedder` |
| Database and search | MongoDB Atlas on GCP | MongoDB Atlas on AWS | unchanged |
| Secrets, identities | Secret Manager, service accounts | Secrets Manager, IAM task roles | environment variables either way |
| WAF, metrics, tracing | Cloud Armor, Cloud Monitoring, Cloud Trace | AWS WAF, CloudWatch, X-Ray | OpenTelemetry exporter |

## 7. Roadmap

- **Multimodal**: architecture diagrams/images described by Gemini vision at ingest time and indexed as chunks.
- **Version diff**: compare two versions of a source and list changed obligations with passages.
- **Re-ranker** (Vertex AI Ranking API) after RRF; compare it in the eval harness.
- **Member management in the UI**: today owners use the API.
- Port the orchestration to **Google ADK** (same nodes as ADK agents) and compare traces.
