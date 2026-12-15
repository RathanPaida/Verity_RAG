"""Benchmark the search indexes in verity/index against a full scan (and optionally Atlas Vector Search).

    python -m scripts.bench_index --sizes 10000,100000 --out docs/bench/index.json
    python -m scripts.bench_index --sizes 10000,100000 --skip-text --atlas "mongodb://localhost:27017/?directConnection=true"

Data is synthetic and seeded: a mixture of clusters with low-rank spread for vectors (embeddings are clustered and
have a low intrinsic dimension; uniform random vectors would be unrealistically hard), Zipf-distributed words for
text. Recall is measured against the exact scan.
"""
from __future__ import annotations

import argparse
import json
import platform
import time
from pathlib import Path

import numpy as np

from verity.index import ExactIndex, HNSWIndex, InvertedIndex
from verity.index.inverted import bm25_scan
from verity.retrieval.hybrid import tokenize

QUERIES, K = 200, 10
SCAN_LIMIT = 200_000  # the reference scan holds every token of the corpus in memory


def vectors(n: int, dim: int, rank: int = 32, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    clusters = max(8, int(n ** 0.5))
    centers = rng.normal(size=(clusters, dim)).astype(np.float32)
    basis = (rng.normal(size=(rank, dim)) / np.sqrt(rank)).astype(np.float32)
    out = np.empty((n, dim), dtype=np.float32)
    for i in range(0, n, 50_000):  # chunked: 1M x 256 stays near 1 GB
        m = min(50_000, n - i)
        x = centers[rng.integers(clusters, size=m)]
        x = x + (rng.normal(size=(m, rank)).astype(np.float32) @ basis) * 1.2
        x += rng.normal(size=(m, dim)).astype(np.float32) * 0.2
        out[i:i + m] = x / np.linalg.norm(x, axis=1, keepdims=True)
    return out


def percentiles(ms: list[float]) -> dict:
    return {"p50_ms": round(float(np.percentile(ms, 50)), 3), "p95_ms": round(float(np.percentile(ms, 95)), 3)}


def timed(fn, queries) -> tuple[list, dict]:
    out, ms = [], []
    for q in queries:
        t0 = time.perf_counter()
        out.append(fn(q))
        ms.append((time.perf_counter() - t0) * 1000)
    return out, percentiles(ms)


def recall(found: list, truth: list[set]) -> float:
    return round(float(np.mean([len({i for i, _ in f} & t) / len(t) for f, t in zip(found, truth, strict=True)])), 4)


def bench_vectors(n: int, dim: int, hnsw: bool, atlas: str | None) -> dict:
    x = vectors(n + QUERIES, dim)
    q, x = x[:QUERIES], x[QUERIES:]
    exact = ExactIndex(x)
    res, lat = timed(lambda v: exact.search(v, K), q)
    truth = [{i for i, _ in r} for r in res]
    row: dict = {"n": n, "dim": dim, "exact": {**lat, "recall": 1.0}}
    print("exact", n, lat, flush=True)
    if hnsw:
        index = HNSWIndex(dim, capacity=n)
        t0 = time.perf_counter()
        for i in range(0, n, 10_000):
            index.extend(x[i:i + 10_000])
            print(f"  hnsw build {min(i + 10_000, n)}/{n} {time.perf_counter() - t0:.0f}s", flush=True)
        row["hnsw"] = {"build_s": round(time.perf_counter() - t0, 1), "m": index.m,
                       "ef_construction": index.ef_construction, "search": []}
        for ef in (16, 32, 64, 128, 256):
            res, lat = timed(lambda v, ef=ef: index.search(v, K, ef=ef), q)
            row["hnsw"]["search"].append({"ef": ef, **lat, "recall": recall(res, truth)})
            print("hnsw", n, row["hnsw"]["search"][-1], flush=True)
    if atlas:
        row["atlas"] = bench_atlas(atlas, x, q, truth)
        print("atlas", n, row["atlas"], flush=True)
    return row


def bench_atlas(uri: str, x: np.ndarray, q: np.ndarray, truth: list[set]) -> dict:
    """The same vectors and queries through $vectorSearch (a real Lucene HNSW index, over the network)."""
    from pymongo import MongoClient
    from pymongo.operations import SearchIndexModel

    db = MongoClient(uri)["verity_bench"]
    coll = db["vectors"]
    coll.drop()
    t0 = time.perf_counter()
    for i in range(0, len(x), 2000):
        coll.insert_many([{"_id": i + j, "v": v.tolist()} for j, v in enumerate(x[i:i + 2000])])
    load_s = time.perf_counter() - t0
    coll.create_search_index(SearchIndexModel(name="v", type="vectorSearch", definition={"fields": [
        {"type": "vector", "path": "v", "numDimensions": int(x.shape[1]), "similarity": "cosine"}]}))
    t0 = time.perf_counter()

    def search(v, candidates):
        rows = coll.aggregate([{"$vectorSearch": {"index": "v", "path": "v", "queryVector": v.tolist(),
                                                  "numCandidates": candidates, "limit": K}},
                               {"$project": {"_id": 1, "s": {"$meta": "vectorSearchScore"}}}])
        return [(r["_id"], r["s"]) for r in rows]

    while not next(iter(coll.list_search_indexes("v")), {}).get("queryable") or len(search(x[-1], 100)) < K \
            or search(x[-1], 200)[0][0] != len(x) - 1:  # queryable is reported before the last batch is indexed
        if time.perf_counter() - t0 > 1800:
            raise TimeoutError("the search index did not become ready")
        time.sleep(2)
    out: dict = {"load_s": round(load_s, 1), "index_s": round(time.perf_counter() - t0, 1), "search": []}
    for candidates in (50, 100, 200):
        res, lat = timed(lambda v, c=candidates: search(v, c), q)
        out["search"].append({"num_candidates": candidates, **lat, "recall": recall(res, truth)})
    coll.drop()
    return out


def bench_text(n: int, words: int = 60, vocab: int = 50_000, seed: int = 0) -> dict:
    rng = np.random.default_rng(seed)
    p = 1 / np.arange(1, vocab + 1) ** 1.07
    cdf = np.cumsum(p / p.sum())
    names = np.array([f"w{i}" for i in range(vocab)])

    def docs():
        for i in range(0, n, 10_000):
            m = min(10_000, n - i)
            ids = np.minimum(np.searchsorted(cdf, rng.random((m, words))), vocab - 1)
            for r in ids:
                yield " ".join(names[r])

    texts = list(docs())
    # 2 common + 2 rare words per query
    qs = [" ".join(names[np.concatenate([rng.integers(20, 500, 2), rng.integers(1000, 20_000, 2)])])
          for _ in range(QUERIES)]
    index = InvertedIndex(tokenize)
    t0 = time.perf_counter()
    index.extend(texts)
    build = time.perf_counter() - t0
    index.search(qs[0], K)
    res, lat = timed(lambda t: index.search(t, K), qs)
    row: dict = {"n": n, "build_s": round(build, 1), "vocabulary": index.vocabulary(), "inverted": lat}
    if n <= SCAN_LIMIT:
        scans = 20 if n <= 10_000 else 3
        ref, scan = timed(lambda t: bm25_scan(t, texts, tokenize)[:K], qs[:scans])
        row["full_scan"] = {"p50_ms": scan["p50_ms"], "queries": scans}
        row["same_results_as_scan"] = all([i for i, _ in a] == [i for i, _ in b] for a, b in zip(res, ref, strict=False))
    print("text", row, flush=True)
    return row


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", default="10000,100000")
    ap.add_argument("--dim", type=int, default=256)
    ap.add_argument("--skip-hnsw", action="store_true")
    ap.add_argument("--skip-text", action="store_true")
    ap.add_argument("--skip-vectors", action="store_true")
    ap.add_argument("--atlas", help="MongoDB URI with Atlas Search (Atlas or mongodb-atlas-local); data is dropped after")
    ap.add_argument("--out")
    a = ap.parse_args()
    report: dict = {"machine": f"{platform.system()} {platform.machine()}, {platform.processor()}",
                    "python": platform.python_version(), "numpy": np.__version__, "k": K, "queries": QUERIES,
                    "vectors": [], "text": []}
    for n in (int(s) for s in a.sizes.split(",")):
        if not a.skip_vectors:
            report["vectors"].append(bench_vectors(n, a.dim, not a.skip_hnsw, a.atlas))
        if not a.skip_text:
            report["text"].append(bench_text(n))
        if a.out:  # after every size: the largest one takes long
            Path(a.out).parent.mkdir(parents=True, exist_ok=True)
            Path(a.out).write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
