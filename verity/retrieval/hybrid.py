"""Hybrid retrieval: Atlas $vectorSearch + Atlas Search ($search, BM25) fused with Reciprocal Rank Fusion.

Both legs share the same metadata filters (engagement, kind, owner, date range, source ids).

Without Atlas Search (local development, CI) each leg uses the local indexes in verity/index: an inverted index
for BM25 and exact or HNSW vector search, built once per corpus version. In production that would hide an outage
behind a much slower path, so there it is disabled: a failing search index raises SearchUnavailable (503).
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np
from pymongo.errors import OperationFailure

from .. import db
from ..config import settings
from ..embeddings import embed_query
from ..index import InvertedIndex, VectorIndex, make_vector_index
from ..lru import LRUCache
from ..repositories import get_repos

log = logging.getLogger("verity.retrieval")


class SearchUnavailable(Exception):
    """The search tier is down and falling back is not allowed (production)."""


def _utc(d: datetime) -> datetime:
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


@dataclass
class Filters:
    engagement_id: str
    kinds: list[str] | None = None
    owners: list[str] | None = None
    source_ids: list[str] | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None

    def mql(self) -> dict:
        """Filter for $vectorSearch and for Python fallbacks (MQL)."""
        c: list[dict] = [{"engagement_id": self.engagement_id}, {"status": "active"}]
        if self.kinds:
            c.append({"kind": {"$in": self.kinds}})
        if self.owners:
            c.append({"owner": {"$in": self.owners}})
        if self.source_ids:
            c.append({"source_id": {"$in": self.source_ids}})
        if self.date_from or self.date_to:
            rng = {}
            if self.date_from:
                rng["$gte"] = self.date_from
            if self.date_to:
                rng["$lte"] = self.date_to
            c.append({"doc_date": rng})
        return {"$and": c}

    def allows(self, d: dict) -> bool:
        """The same filter for documents already in memory (engagement and status are fixed by the corpus)."""
        if self.kinds and d.get("kind") not in self.kinds:
            return False
        if self.owners and d.get("owner") not in self.owners:
            return False
        if self.source_ids and d.get("source_id") not in self.source_ids:
            return False
        if self.date_from or self.date_to:
            day = d.get("doc_date")
            if day is None:
                return False
            return not ((self.date_from and _utc(day) < _utc(self.date_from))
                        or (self.date_to and _utc(day) > _utc(self.date_to)))
        return True

    def is_open(self) -> bool:
        return not (self.kinds or self.owners or self.source_ids or self.date_from or self.date_to)

    def search_clauses(self) -> list[dict]:
        """Same filter expressed as Atlas Search compound.filter clauses."""
        c: list[dict] = [{"equals": {"path": "engagement_id", "value": self.engagement_id}},
                         {"equals": {"path": "status", "value": "active"}}]
        for path, vals in (("kind", self.kinds), ("owner", self.owners), ("source_id", self.source_ids)):
            if vals:
                c.append({"in": {"path": path, "value": vals}})
        if self.date_from or self.date_to:
            rng: dict = {"path": "doc_date"}
            if self.date_from:
                rng["gte"] = self.date_from
            if self.date_to:
                rng["lte"] = self.date_to
            c.append({"range": rng})
        return c


@dataclass
class Hit:
    chunk_id: str
    source_id: str
    title: str
    kind: str
    section_path: list[str]
    text: str
    doc_date: datetime | None
    fields: dict | None
    score: float = 0.0
    vector_rank: int | None = None
    text_rank: int | None = None
    vector_score: float | None = None
    text_score: float | None = None
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_doc(cls, d: dict) -> Hit:
        return cls(chunk_id=d["_id"], source_id=d["source_id"], title=d.get("title", ""), kind=d.get("kind", ""),
                   section_path=d.get("section_path", []), text=d["text"], doc_date=d.get("doc_date"),
                   fields=d.get("fields"))

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


_TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "was", "were", "be", "by", "with",
    "what", "which", "how", "why", "when", "who", "does", "do", "did", "has", "have", "this", "that", "it", "its",
    "at", "as", "from",
}


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


def stem(tok: str) -> str:
    for suf in ("ings", "ing", "ies", "ed", "es", "s"):
        if len(tok) > len(suf) + 3 and tok.endswith(suf):
            return tok[: -len(suf)] + ("y" if suf == "ies" else "")
    return tok


def stems(text: str) -> set[str]:
    return {stem(t) for t in tokenize(text)}


class LocalCorpus:
    """In-memory indexes over one engagement's active chunks, valid for one corpus version."""

    def __init__(self, docs: list[dict], ann_min_chunks: int):
        self.text = InvertedIndex(tokenize)
        self.stems: dict[str, int] = {}  # document frequency of word stems, for informative_coverage
        vectors, self._vector_docs = [], []
        for i, d in enumerate(docs):
            body = f"{d.get('title', '')} {d['text']}"
            self.text.add(body)
            for t in stems(body):
                self.stems[t] = self.stems.get(t, 0) + 1
            v = d.pop("embedding", None)
            if v:
                vectors.append(v)
                self._vector_docs.append(i)
        self.docs = docs
        self.vector: VectorIndex | None = make_vector_index(vectors, ann_min_chunks) if vectors else None
        self._rows = np.asarray(self._vector_docs, dtype=np.int64)

    @classmethod
    def load(cls, engagement_id: str, ann_min_chunks: int) -> LocalCorpus:
        return cls(list(db.chunks().find(Filters(engagement_id).mql())), ann_min_chunks)

    def _mask(self, f: Filters) -> np.ndarray | None:
        return None if f.is_open() else np.fromiter((f.allows(d) for d in self.docs), dtype=bool, count=len(self.docs))

    def search_text(self, query: str, f: Filters, k: int) -> list[tuple[dict, float]]:
        return [(dict(self.docs[i]), s) for i, s in self.text.search(query, k, self._mask(f))]

    def search_vector(self, vector: list[float], f: Filters, k: int) -> list[tuple[dict, float]]:
        if self.vector is None:
            return []
        mask = self._mask(f)
        hits = self.vector.search(vector, k, None if mask is None else mask[self._rows])
        return [(dict(self.docs[self._vector_docs[i]]), (1 + s) / 2) for i, s in hits]  # same scale as Atlas

    def idf(self) -> dict[str, float]:
        """IDF over word stems; "__max__" is the value of a word the corpus never mentions."""
        n = len(self.docs)
        return {t: math.log(1 + (n + 1) / (c + 0.5)) for t, c in self.stems.items()} \
            | {"__max__": math.log(1 + (n + 1) / 0.5)}


class HybridRetriever:
    """Search over one or both legs. Holds the local index cache and which backend served the last query."""

    PROJECT = {"embedding": 0}  # noqa: RUF012

    def __init__(self, max_local_corpora: int = 8):
        self._corpora: LRUCache[tuple[str, str], LocalCorpus] = LRUCache(max_local_corpora)
        self._backend = {"vector": "unknown", "text": "unknown"}

    def backends(self) -> dict:
        return dict(self._backend)

    def corpus(self, engagement_id: str) -> LocalCorpus:
        """Built on first use after every corpus change; the key changes with the version, so it is never stale."""
        key = (engagement_id, get_repos().engagements.version_key(engagement_id))
        return self._corpora.get_or_compute(key, lambda: LocalCorpus.load(engagement_id, settings.ann_min_chunks))

    def _fallback(self, leg: str, e: OperationFailure, name: str) -> None:
        if not settings.allow_search_fallback:
            log.error("%s search unavailable: %s", leg, e, extra={"event": "search_unavailable", "leg": leg})
            raise SearchUnavailable(f"{leg} search is unavailable") from e
        if self._backend[leg] != name and not db.is_mock():
            log.warning("%s search is served by the local index (%s)", leg, e, extra={"event": "search_fallback",
                                                                                      "leg": leg})
        self._backend[leg] = name

    def vector(self, query: str, f: Filters, k: int) -> list[tuple[dict, float]]:
        qv = embed_query(query, f.engagement_id)
        pipeline = [
            {"$vectorSearch": {"index": settings.vector_index, "path": "embedding", "queryVector": qv,
                               "numCandidates": max(100, k * 15), "limit": k, "filter": f.mql()}},
            {"$project": {**self.PROJECT, "_score": {"$meta": "vectorSearchScore"}}},
        ]
        try:
            docs = list(db.chunks().aggregate(pipeline))
            self._backend["vector"] = "atlas"
            return [(d, d.pop("_score")) for d in docs]
        except OperationFailure as e:
            self._fallback("vector", e, "local-vector")
            return self.corpus(f.engagement_id).search_vector(qv, f, k)

    def text(self, query: str, f: Filters, k: int) -> list[tuple[dict, float]]:
        pipeline = [
            {"$search": {"index": settings.text_index, "compound": {
                "must": [{"text": {"query": query, "path": ["text", "title", "section_path"]}}],
                "filter": f.search_clauses()}}},
            {"$limit": k},
            {"$project": {**self.PROJECT, "_score": {"$meta": "searchScore"}}},
        ]
        try:
            docs = list(db.chunks().aggregate(pipeline))
            self._backend["text"] = "atlas"
            return [(d, d.pop("_score")) for d in docs]
        except OperationFailure as e:
            self._fallback("text", e, "local-bm25")
            return self.corpus(f.engagement_id).search_text(query, f, k)

    def search(self, query: str, f: Filters, k: int | None = None, mode: str = "hybrid") -> list[Hit]:
        k = k or settings.top_k
        pool = k * 3
        vec = self.vector(query, f, pool) if mode in ("vector", "hybrid") else []
        txt = self.text(query, f, pool) if mode in ("text", "hybrid") else []

        docs: dict[str, dict] = {}
        for d, _ in vec + txt:
            docs.setdefault(d["_id"], d)
        fused = rrf_fuse([([d["_id"] for d, _ in vec], settings.vector_weight),
                          ([d["_id"] for d, _ in txt], settings.text_weight)], settings.rrf_k)

        hits = []
        vrank = {d["_id"]: (i, s) for i, (d, s) in enumerate(vec, 1)}
        trank = {d["_id"]: (i, s) for i, (d, s) in enumerate(txt, 1)}
        for cid, score in sorted(fused.items(), key=lambda x: x[1], reverse=True)[:k]:
            h = Hit.from_doc(docs[cid])
            h.score = round(score, 5)
            if cid in vrank:
                h.vector_rank, h.vector_score = vrank[cid][0], round(vrank[cid][1], 4)
            if cid in trank:
                h.text_rank, h.text_score = trank[cid][0], round(trank[cid][1], 4)
            hits.append(h)
        return hits


def informative_coverage(query: str, text: str, idf: dict[str, float]) -> float:
    """Share of the query's information (IDF mass) present in text. Rare query terms that the corpus
    never mentions (e.g. 'SOC', 'bill') pull coverage down - a cheap answerability signal."""
    q = stems(query)
    if not q:
        return 0.0
    mx = idf.get("__max__", 5.0)
    total = sum(idf.get(t, mx) for t in q)
    present = stems(text)
    return sum(idf.get(t, mx) for t in q if t in present) / total


def rrf_fuse(ranked_lists: list[tuple[list[str], float]], k: int = 60) -> dict[str, float]:
    """Reciprocal Rank Fusion. ranked_lists = [(ids_in_rank_order, weight)]."""
    scores: dict[str, float] = {}
    for ids, w in ranked_lists:
        for rank, cid in enumerate(ids, 1):
            scores[cid] = scores.get(cid, 0.0) + w / (k + rank)
    return scores


# ----------------------------------------------------------------------------- process-wide retriever

_retriever = HybridRetriever()


def get_retriever() -> HybridRetriever:
    return _retriever


def hybrid_search(query: str, f: Filters, k: int | None = None, mode: str = "hybrid") -> list[Hit]:
    return _retriever.search(query, f, k, mode)


def backends() -> dict:
    return _retriever.backends()


def corpus_idf(engagement_id: str) -> dict[str, float]:
    return _retriever.corpus(engagement_id).idf()


def expand_context(engagement_id: str, chunk_id: str, window: int = 1) -> list[Hit]:
    """Neighbouring passages of a chunk, for follow-ups in distant sections. Only within the engagement: the ID
    may come from model output, so a chunk of another client must look like it does not exist."""
    return [Hit.from_doc(d) for d in get_repos().chunks.neighbours(engagement_id, chunk_id, window)]
