"""Vector search behind one interface, and the choice between exact and approximate."""
from __future__ import annotations

from typing import Protocol

import numpy as np


class VectorIndex(Protocol):
    def __len__(self) -> int: ...

    def search(self, query, k: int, allowed: np.ndarray | None = None) -> list[tuple[int, float]]:
        """Top-k (row, cosine similarity), best first, among the allowed rows (boolean mask)."""


def as_rows(vectors) -> np.ndarray:
    rows = np.asarray(vectors, dtype=np.float32)
    if rows.ndim != 2:
        raise ValueError("expected a 2-D array of vectors")
    return rows


def top_k(sims: np.ndarray, rows: np.ndarray | None, k: int) -> list[tuple[int, float]]:
    """Select the k best in O(n) (introselect), then sort only those: O(n + k log k) instead of O(n log n).
    Ties go to the lower row. Selection alone would pick any of the rows that tie for the last place, so it only
    finds the k-th best value and every row that reaches it competes in the sort."""
    k = min(k, len(sims))
    if k <= 0:
        return []
    cut = sims[np.argpartition(-sims, k - 1)[k - 1]]
    best = np.flatnonzero(sims >= cut)
    best = best[np.lexsort((best, -sims[best]))][:k]
    ids = best if rows is None else rows[best]
    return [(int(i), float(s)) for i, s in zip(ids, sims[best], strict=True)]


class ExactIndex:
    """Full scan: O(n d) per query, 100% recall. The baseline every approximate index is measured against, and
    the right choice for small corpora, where it beats graph search outright."""

    def __init__(self, vectors):
        self._x = as_rows(vectors)

    def __len__(self) -> int:
        return len(self._x)

    def search(self, query, k: int, allowed: np.ndarray | None = None) -> list[tuple[int, float]]:
        q = np.asarray(query, dtype=np.float32)
        if allowed is None:
            return top_k(self._x @ q, None, k)
        rows = np.flatnonzero(allowed)
        return top_k(self._x[rows] @ q, rows, k)


def make_vector_index(vectors, ann_min_rows: int) -> VectorIndex:
    """Exact below the threshold, HNSW above it. Vectors must be L2-normalised (dot product = cosine)."""
    rows = as_rows(vectors)
    if len(rows) < ann_min_rows:
        return ExactIndex(rows)
    from .hnsw import HNSWIndex

    index = HNSWIndex(rows.shape[1], capacity=len(rows))
    index.extend(rows)
    return index
