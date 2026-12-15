"""Inverted index with BM25 ranking.

    term -> posting list: (document numbers, term frequencies)

A query touches only the posting lists of its own terms, so its cost depends on how common the words are, not on
how large the corpus is. Scoring a corpus by re-tokenising every document costs O(total tokens) per query.

    n documents, L tokens in total, df(t) documents containing term t, k results
    build   O(L) time, O(L) space (one posting per distinct term per document)
    search  O(P + m + k log k), P = sum of df(t) over the query terms, m = documents matching at least one term
            (P log P instead of P for rare terms, where sorting a few postings beats touching an n-sized array)
"""
from __future__ import annotations

import math
from array import array
from collections import Counter
from collections.abc import Callable, Iterable

import numpy as np

from .vector import top_k


class InvertedIndex:
    def __init__(self, tokenize: Callable[[str], list[str]], k1: float = 1.5, b: float = 0.75):
        self.tokenize, self.k1, self.b = tokenize, k1, b
        self._docs: dict[str, array] = {}  # term -> document numbers, ascending
        self._tfs: dict[str, array] = {}  # term -> term frequency, aligned with _docs
        self._lengths = array("I")
        self._frozen: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    def __len__(self) -> int:
        return len(self._lengths)

    def add(self, text: str) -> int:
        """Append one document; returns its number (0, 1, 2 ...)."""
        doc = len(self._lengths)
        terms = self.tokenize(text)
        self._lengths.append(len(terms))
        for term, tf in Counter(terms).items():
            if term not in self._docs:
                self._docs[term], self._tfs[term] = array("I"), array("I")
            self._docs[term].append(doc)
            self._tfs[term].append(tf)
            self._frozen.pop(term, None)
        return doc

    def extend(self, texts: Iterable[str]) -> None:
        for t in texts:
            self.add(t)

    def df(self, term: str) -> int:
        """Number of documents containing the term."""
        return len(self._docs.get(term, ()))

    def vocabulary(self) -> int:
        return len(self._docs)

    def _postings(self, term: str) -> tuple[np.ndarray, np.ndarray] | None:
        if term not in self._docs:
            return None
        if term not in self._frozen:  # zero-copy views, made once per term and dropped when the list grows
            self._frozen[term] = (np.frombuffer(self._docs[term], dtype=np.uint32).astype(np.int64),
                                  np.frombuffer(self._tfs[term], dtype=np.uint32).astype(np.float64))
        return self._frozen[term]

    def search(self, query: str, k: int, allowed: np.ndarray | None = None) -> list[tuple[int, float]]:
        """Top-k (document, BM25 score), best first. `allowed` is a boolean mask over documents: scores and
        statistics are then exactly those of an index holding only the allowed documents."""
        n = len(self) if allowed is None else int(allowed.sum())
        if n == 0 or k <= 0:
            return []
        lengths = np.frombuffer(self._lengths, dtype=np.uint32).astype(np.float64)
        avgdl = (lengths.mean() if allowed is None else lengths[allowed].mean()) or 1.0
        found: list[np.ndarray] = []
        parts: list[np.ndarray] = []
        for term in self.tokenize(query):  # a repeated query term counts twice, as in the BM25 formula
            hit = self._postings(term)
            if hit is None:
                continue
            docs, tfs = hit
            if allowed is not None:
                keep = allowed[docs]
                docs, tfs = docs[keep], tfs[keep]
            df = len(docs)
            if not df:
                continue
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            found.append(docs)
            parts.append(idf * tfs * (self.k1 + 1) / (tfs + self.k1 * (1 - self.b + self.b * lengths[docs] / avgdl)))
        if not found:
            return []
        hits, weights = np.concatenate(found), np.concatenate(parts)
        if len(hits) * 20 < len(self):  # rare terms: merge the few postings
            matched, slot = np.unique(hits, return_inverse=True)
            scores = np.bincount(slot, weights=weights)
        else:  # common terms: accumulate into one array over all documents
            totals = np.bincount(hits, weights=weights, minlength=len(self))
            matched = np.flatnonzero(totals)
            scores = totals[matched]
        return top_k(scores, matched, k)  # ties go to the earlier document


def bm25_scan(query: str, texts: list[str], tokenize: Callable[[str], list[str]], k1: float = 1.5,
              b: float = 0.75) -> list[tuple[int, float]]:
    """The textbook formula applied to every document: O(L) per query. The oracle that tests and the benchmark
    compare InvertedIndex with; not used to serve queries."""
    q, toks = tokenize(query), [tokenize(t) for t in texts]
    n = len(toks)
    avgdl = (sum(map(len, toks)) / n if n else 0) or 1.0
    df = Counter(t for ts in toks for t in set(ts))
    out = []
    for i, ts in enumerate(toks):
        tf = Counter(ts)
        s = sum(math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) * tf[t] * (k1 + 1)
                / (tf[t] + k1 * (1 - b + b * len(ts) / avgdl)) for t in q if tf[t])
        if s > 0:
            out.append((i, s))
    return sorted(out, key=lambda x: (-x[1], x[0]))
