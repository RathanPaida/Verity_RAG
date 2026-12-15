# Search indexes: how they work and what they cost

`verity/index` implements the two data structures behind hybrid search from scratch: an **inverted index** for BM25
and **HNSW** for vectors, next to an exact scan as the baseline. They serve local development and CI. Production uses
the same structures inside Atlas Search (Lucene); see [ADR 0009](adr/0009-own-indexes-for-local-search.md).

## Complexity

*n* documents, *L* tokens in total, *d* vector dimensions, *k* results, *M* links per node, *ef* beam width,
*df(t)* documents containing term *t*, *P* = Σ df(t) over the query terms.

| | Build | Query | Space | Exact? |
|---|---|---|---|---|
| Full-text scan (before) | – | O(L) | – | yes |
| **Inverted index** | O(L) | O(P + k log k) | O(postings) ≤ O(L) | yes, same scores |
| Vector scan | – | O(n·d + k log k) | O(n·d) | yes |
| **HNSW** | O(n · ef_c · M · d · log n) | O(ef · M · d · log n), expected | O(n · (d + M)) | no: recall depends on *ef* |

- The inverted index only reads the posting lists of the query's own words, so its cost follows how common the words
  are, not how large the corpus is.
- Selecting the top *k* uses introselect, O(n), and sorts only the winners. Ties go to the earlier document.
- HNSW is a skip list turned into a graph: sparse upper layers to get near the target in about log *n* steps, then a
  beam search of width *ef* in the bottom layer, which holds every node.
- Neighbours are chosen with the diversity heuristic of the HNSW paper. Linking simply the nearest *M* leaves clusters
  without a way out; a test fails without it.
- A filter is applied while collecting results, not while walking, because walking only through allowed nodes would
  cut the graph apart. If the filter leaves few rows, they are scanned exactly.

## Measurements

Top-10 search, 200 queries, one thread, median latency. Synthetic, seeded data: 256-dimensional clustered vectors with
low intrinsic dimension; texts of 60 Zipf-distributed words. Laptop (i7-13650HX), Python 3.10, NumPy 2.2. Raw data:
[bench/index.json](bench/index.json).

### Keyword search

| Documents | Full scan | Inverted index | Speed-up | Build |
|---|---|---|---|---|
| 10,000 | 343 ms | 0.11 ms | 3,300× | 0.4 s |
| 100,000 | 3,436 ms | 0.62 ms | 5,500× | 5.4 s |
| 1,000,000 | not run | 11 ms | – | 52 s |

Where both ran they return identical results. The index is not constant either: the queries contain two common words, and
their posting lists grow with the corpus. In the test suite this cut the median offline agent run from 148 ms to 10 ms.

### Vector search

| Vectors | Method | Median | p95 | Recall@10 | Build |
|---|---|---|---|---|---|
| 10,000 | exact scan | 0.25 ms | 0.41 ms | 1.000 | – |
| | HNSW, ef = 32 | 0.85 ms | 1.26 ms | 0.9995 | 42 s |
| | Atlas, 100 candidates | 3.9 ms | 5.1 ms | 0.997 | 2 s |
| 100,000 | exact scan | 3.25 ms | 3.87 ms | 1.000 | – |
| | HNSW, ef = 16 | 0.83 ms | 1.38 ms | 0.825 | 487 s |
| | HNSW, ef = 32 | 1.13 ms | 2.10 ms | 0.964 | |
| | HNSW, ef = 64 | 1.83 ms | 2.98 ms | 0.9995 | |
| | Atlas, 50 candidates | 11.2 ms | 15.0 ms | 0.873 | 6 s |
| | Atlas, 100 candidates | 9.7 ms | 12.6 ms | 0.948 | |
| | Atlas, 200 candidates | 7.4 ms | 9.5 ms | 0.994 | |
| 1,000,000 | exact scan | 28 ms | 34 ms | 1.000 | – |

What they show:
1. **The asymptotics are right, the constants decide.** From 10k to 100k vectors the scan became 13 times slower, HNSW
   (ef = 64) only 1.4 times. But the scan is one BLAS call and the graph walk is Python, so at 10k the "slow" algorithm
   is five times faster at the same recall.
2. **An index has to earn its build time.** At 100k HNSW saves 1.4 ms per query and takes 487 s to build: about 340,000
   queries until it pays off. A corpus that changes daily never gets there. Even a million vectors take the scan only
   28 ms, little next to a model call. So `ANN_MIN_CHUNKS` is 200,000 by default and the scan is the normal local path.
3. **Recall is a setting, not a property.** The same `ef` gives less recall on a larger corpus, and Atlas behaves the same
   way: 100 candidates were enough at 10k (0.997) and not at 100k (0.948). Verity asks for 15 candidates per result, at
   least 100. Corpora near 100k chunks per client need more; measure with `scripts/bench_index.py --atlas`.

Limits of these numbers:
- Atlas ran as `mongodb-atlas-local` in a container with 2 GB on the same laptop, so its latency includes a network
  hop, BSON encoding and a shared CPU. Compare its recall, not its speed, with the in-process indexes. It got faster
  with more candidates because of warm-up: the runs were in that order.
- The machine was in use during the vector runs. Differences below about 30% mean nothing.
- At one million only the scan and the inverted index were measured. Building the HNSW graph would take well over an hour
  in pure Python, and neither it nor the reference text scan fits into the laptop's free memory.
- Real embeddings can be harder or easier than these clusters.

Reproduce: `python -m scripts.bench_index --sizes 10000,100000 [--atlas <uri>]`, and `--sizes 1000000 --skip-hnsw`.
