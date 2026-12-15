# Performance

Models are simulated here: every call sleeps for a fixed time. That measures what the code controls (waiting, parallel
work, contention), repeats exactly and costs nothing. It does **not** predict latency with real models; for that see
[EVALUATION.md](EVALUATION.md) (median 29 s on the free tier, before research became parallel).

## Parallel research

The supervisor splits a question into up to four sub-questions. Their research loops are independent and run at the
same time. Simulated model latency 800 ms, median of 5 runs (`python -m scripts.bench_agent`):

| Sub-questions | Model calls | One after another | Parallel | Speed-up |
|---|---|---|---|---|
| 1 | 5 | 4.1 s | 4.0 s | 1.0× |
| 2 | 7 | 5.7 s | 4.1 s | 1.4× |
| 4 | 11 | 8.9 s | 4.1 s | 2.2× |

The time no longer depends on the number of sub-questions. What remains is the chain supervisor → research → analyst →
verifier → writer, where each step needs the previous one's output.

## Load

API processes on one laptop against `mongodb-atlas-local` (search, transactions, shared state and checkpoints are real;
models take 300 ms per call). No cache, no rate limit. `scripts/load_test.py`:

| Request | Users | 1 process | 4 processes |
|---|---|---|---|
| `/search` (hybrid, 2 Atlas queries) | 1 | 18 ms median | 16 ms |
| | 16 | 152/s, p95 140 ms | **383/s**, p95 60 ms |
| `/ask` (5 model calls) | 1 | 1.9 s median | 1.9 s |
| | 32 | 15.1/s, p95 2.3 s | 15.6/s, p95 2.2 s |
| `/jobs/ask` (2 runs at a time per process) | 16 | 1.1/s, submitted in 80 ms (p95) | **3.3/s**, 56 ms |

No errors in 1,826 requests.

- **Processes share nothing but the database**, so adding some adds throughput: 2.5 times for search, 3 times for jobs. It
  is not 4 times because the load generator, the database and all processes compete for the same CPU.
- **Agent runs wait for models, not for the CPU.** One process carries 32 of them at the latency of a single one. In
  production the model quota is the limit, which is why `worker_max_instances` caps how many run at once.
- **Submitting a job stays fast while the queue is full.** The wait moves to the queue, where it is visible and alerted on.

## Cache and state

| Operation | Before | Now |
|---|---|---|
| Is a cached answer still valid? | list all source and memory IDs, O(sources + memories) | read one version number, O(1) |
| Find a similar earlier question | compare with up to 500 answers in Python | vector index, O(log n) |
| Limit of 30 requests per minute, 5 instances × 2 processes | 300 | 30 |
| Embedding cache on Cloud Run | file in instance memory, unbounded, one per instance | shared collection with TTL |
