# ADR 0009: Own inverted and HNSW indexes for local search, none in production

Status: accepted

## Context
Without Atlas Search the code compared the query with every chunk and tokenised the whole corpus again for every
question. That was the slowest part of tests and the offline demo. Worse, production used the same path silently when
a search index was missing, turning an outage into mysteriously slow answers.

## Decision
- `verity/index` implements an inverted index (BM25) and HNSW, next to an exact scan. They are built once per corpus
  version and engagement and kept in an LRU cache. [INDEXING.md](../INDEXING.md) has the complexity and measurements.
- Vector search uses the exact scan up to `ANN_MIN_CHUNKS`, because the measurements say so: a vectorised scan beats
  a graph walk in Python until the corpus is large.
- In production (`ALLOW_SEARCH_FALLBACK=0`) local search is off. A missing index fails the readiness probe, requests
  answer 503, and an alert fires.

## Why not a library (hnswlib, FAISS, Tantivy)?
For serving production traffic a library would be the right choice, and Atlas (Lucene) plays that role here. Locally,
a few hundred readable lines avoid native dependencies and document how the production indexes behave, including why
recall depends on `numCandidates`.
