"""HNSW: Hierarchical Navigable Small World graph (Malkov & Yashunin, 2016) for approximate nearest neighbours.

Every vector is a node in a layered proximity graph. Upper layers are exponentially sparser, like the express
lanes of a skip list: a search descends greedily from the top to find a good neighbourhood, then explores the
bottom layer with a beam of width `ef`.

    n vectors of dimension d, M links per node, beam widths ef (search) and efc (construction)
    search  O(ef M d log n) expected: ~log n greedy steps down, then ~ef nodes expanded at the bottom
    insert  O(efc M d log n), because inserting is a search plus linking
    build   O(n efc M d log n)
    space   O(n (d + M)): vectors plus links; level probability 1/M keeps all upper layers below n/M nodes

Choices that matter:
* Neighbours are picked with the paper's diversity heuristic (Algorithm 4): a candidate is linked only if it is
  closer to the new node than to any neighbour already chosen. Linking the plain nearest M makes tight clusters
  with no way out, and recall collapses on clustered data (which embeddings are).
* Filters are applied while collecting results, not while walking: walking only through allowed nodes would
  disconnect the graph. When a filter leaves few rows, scanning them exactly is both faster and exact.
* Vectors must be L2-normalised, so the dot product is the cosine similarity.
* There is no delete. An engagement's index is rebuilt when its corpus version changes (retrieval/hybrid.py).
"""
from __future__ import annotations

import heapq
import math
import random

import numpy as np

from .vector import as_rows, top_k


class HNSWIndex:
    EXACT_FILTER_ROWS = 2_000  # below this many allowed rows a filtered query is answered by a scan

    def __init__(self, dim: int, m: int = 16, ef_construction: int = 100, ef_search: int = 64, seed: int = 7,
                 capacity: int = 1024):
        if m < 2:
            raise ValueError("m must be >= 2")
        self.dim, self.m, self.m0 = dim, m, 2 * m  # the bottom layer carries most of the search: twice the links
        self.ef_construction, self.ef_search = max(ef_construction, m), ef_search
        self._level_scale = 1 / math.log(m)
        self._rng = random.Random(seed)  # deterministic graphs, reproducible benchmarks
        self._x: np.ndarray = np.empty((max(1, capacity), dim), dtype=np.float32)
        self._n = 0
        self._links: list[list[list[int]]] = []  # node -> layer -> neighbours
        self._entry = -1
        self._top = -1
        self._seen: np.ndarray = np.zeros(max(1, capacity), dtype=np.int64)  # visit stamps
        self._stamp = 0

    def __len__(self) -> int:
        return self._n

    # ------------------------------------------------------------------ build

    def extend(self, vectors) -> None:
        for v in as_rows(vectors):
            self.add(v)

    def add(self, vector) -> int:
        node = self._n
        if node == len(self._x):  # double the capacity: amortised O(d) per insert
            self._x = np.concatenate([self._x, np.empty_like(self._x)])
            self._seen = np.concatenate([self._seen, np.zeros_like(self._seen)])
        self._x[node] = vector
        self._n += 1
        # 1 - random() is in (0, 1], so the logarithm is always defined
        level = int(-math.log(1.0 - self._rng.random()) * self._level_scale)
        self._links.append([[] for _ in range(level + 1)])
        if self._entry < 0:
            self._entry, self._top = node, level
            return node

        q = self._x[node]
        near = [(float(self._x[self._entry] @ q), self._entry)]
        for layer in range(self._top, level, -1):
            near = self._explore(q, near, 1, layer)
        for layer in range(min(self._top, level), -1, -1):
            near = self._explore(q, near, self.ef_construction, layer)
            chosen = self._diverse(near, self.m)
            self._links[node][layer] = [i for _, i in chosen]
            for sim, other in chosen:
                self._link_back(other, node, sim, layer)
        if level > self._top:
            self._entry, self._top = node, level
        return node

    def _link_back(self, node: int, new: int, sim: float, layer: int) -> None:
        links = self._links[node][layer]
        links.append(new)
        cap = self.m0 if layer == 0 else self.m
        if len(links) > cap:  # full: re-select, so the node keeps links in every direction
            sims = self._x[links] @ self._x[node]
            ranked = sorted(zip(sims.tolist(), links, strict=True), reverse=True)
            self._links[node][layer] = [i for _, i in self._diverse(ranked, cap)]

    def _diverse(self, ranked: list[tuple[float, int]], m: int) -> list[tuple[float, int]]:
        """Algorithm 4 with "keep pruned": fill up with the nearest rejected candidates. `ranked`: best first."""
        if len(ranked) <= m:
            return ranked
        ids = [i for _, i in ranked]
        block = self._x[ids]
        between = block @ block.T
        kept: list[int] = []
        rejected: list[int] = []
        for pos, (sim, _) in enumerate(ranked):
            if len(kept) == m:
                break
            (kept if not kept or sim > between[pos, kept].max() else rejected).append(pos)
        kept += rejected[:m - len(kept)]
        return [ranked[p] for p in sorted(kept)]

    # ------------------------------------------------------------------ search

    def _explore(self, q: np.ndarray, start: list[tuple[float, int]], ef: int, layer: int,
                 allowed: np.ndarray | None = None) -> list[tuple[float, int]]:
        """Best-first beam search in one layer: up to ef (similarity, node) pairs, best first."""
        self._stamp += 1
        seen, stamp = self._seen, self._stamp
        todo: list[tuple[float, int]] = []  # max-heap (negated)
        best: list[tuple[float, int]] = []  # min-heap of the ef best allowed nodes
        for sim, i in start:
            seen[i] = stamp
            heapq.heappush(todo, (-sim, i))
            if allowed is None or allowed[i]:
                heapq.heappush(best, (sim, i))
        while todo:
            neg, i = heapq.heappop(todo)
            if len(best) >= ef and -neg < best[0][0]:
                break  # everything left is farther away than the worst result
            fresh = [j for j in self._links[i][layer] if seen[j] != stamp]
            if not fresh:
                continue
            seen[fresh] = stamp
            for j, sim in zip(fresh, (self._x[fresh] @ q).tolist(), strict=True):  # one matrix product per hop
                if len(best) < ef or sim > best[0][0]:
                    heapq.heappush(todo, (-sim, j))
                    if allowed is None or allowed[j]:
                        heapq.heappush(best, (sim, j))
                        if len(best) > ef:
                            heapq.heappop(best)
        return sorted(best, reverse=True)

    def search(self, query, k: int, allowed: np.ndarray | None = None, ef: int | None = None) \
            -> list[tuple[int, float]]:
        if not self._n or k <= 0:
            return []
        q = np.asarray(query, dtype=np.float32)
        if allowed is not None:
            rows = np.flatnonzero(allowed)
            if len(rows) <= max(k, self.EXACT_FILTER_ROWS):
                return top_k(self._x[rows] @ q, rows, k)
        near = [(float(self._x[self._entry] @ q), self._entry)]
        for layer in range(self._top, 0, -1):
            near = self._explore(q, near, 1, layer)
        found = self._explore(q, near, max(k, ef or self.ef_search), 0, allowed)
        return [(i, sim) for sim, i in sorted(found, key=lambda x: (-x[0], x[1]))[:k]]
