# ADR 0007: Agent runs and ingestion are background jobs

Status: accepted

## Context
An agent run takes about 30 s and minutes under rate limits; parsing and embedding an upload can take longer. Inside
an HTTP request that means: a dropped connection loses the answer, the platform's 300 s limit cuts work off while it
keeps spending tokens, untrusted PDFs are parsed in the process that serves everyone, and capacity for slow work and
for fast reads cannot be scaled separately.

## Decision
- `POST /jobs/ask` and `POST /ingest` store a job document and publish its ID. A separate worker service runs it.
- The queue is Pub/Sub with a push subscription: redelivery with backoff, a dead-letter topic and scale-to-zero
  workers come with it. Locally, a thread pool implements the same `JobQueue` interface.
- Delivery is at least once, so correctness lives in the database, not in the queue. A worker *claims* a job with one
  atomic update and holds a lease. A duplicate delivery finds no claimable job. When a worker dies, its lease expires
  and a redelivery takes over; its late result, should it wake up, no longer matches and is discarded.
- `Idempotency-Key` makes repeated submissions return the first job (unique index).
- Progress events are written to the job document and streamed as server-sent events by any API instance.
- The synchronous `POST /ask` stays for scripts, bounded by a deadline (see `verity/deadline.py`).

## Alternatives
- **Cloud Tasks**: similar, but no dead-letter queue and a lower limit for payload inspection.
- **Celery/RQ with Redis**: another stateful system to run, and workers that cannot scale to zero.
- **Claims only, with workers polling MongoDB**: simplest, but polling keeps instances alive around the clock.

## Consequences
Clients need two requests and a stream instead of one request. Jobs must be safe to repeat: ingestion is (content hash,
versions), purges are, and an agent run only costs money twice if a worker dies mid-run.
