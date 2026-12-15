"""The from-scratch data structures, checked against simple reference implementations on random input."""
import random

import numpy as np
import pytest

from verity.index import ExactIndex, HNSWIndex, InvertedIndex, make_vector_index
from verity.index.inverted import bm25_scan
from verity.lru import LRUCache
from verity.retrieval.hybrid import tokenize

RNG = np.random.default_rng(3)


def unit(x: np.ndarray) -> np.ndarray:
    return (x / np.linalg.norm(x, axis=1, keepdims=True)).astype(np.float32)


def clustered(n: int, dim: int = 48, clusters: int = 40) -> np.ndarray:
    centers = RNG.normal(size=(clusters, dim))
    return unit(centers[RNG.integers(clusters, size=n)] + 0.5 * RNG.normal(size=(n, dim)))


# ----------------------------------------------------------------------------- inverted index

@pytest.fixture(scope="module")
def corpus() -> list[str]:
    rnd = random.Random(1)
    words = [f"w{i}" for i in range(300)]
    weights = [1 / (i + 1) for i in range(300)]  # few very common, many rare words
    return [" ".join(rnd.choices(words, weights, k=rnd.randint(1, 60))) for _ in range(400)]


def test_inverted_index_equals_full_scan(corpus):
    index = InvertedIndex(tokenize)
    index.extend(corpus)
    for query in ("w0 w1", "w250 w299", "w5 w5 w120", "w7", "unknown", ""):
        expected = bm25_scan(query, corpus, tokenize)
        got = index.search(query, k=len(corpus))
        assert [i for i, _ in got] == [i for i, _ in expected]
        assert [s for _, s in got] == pytest.approx([s for _, s in expected])
        assert index.search(query, k=5) == got[:5]


def test_filtered_search_scores_like_an_index_of_only_the_allowed_documents(corpus):
    index = InvertedIndex(tokenize)
    index.extend(corpus)
    allowed = np.arange(len(corpus)) % 3 == 0
    rows = np.flatnonzero(allowed).tolist()
    expected = bm25_scan("w3 w40 w200", [corpus[i] for i in rows], tokenize)
    got = index.search("w3 w40 w200", 1000, allowed)
    assert [i for i, _ in got] == [rows[i] for i, _ in expected]
    assert [s for _, s in got] == pytest.approx([s for _, s in expected])
    assert index.search("w3", 5, np.zeros(len(corpus), dtype=bool)) == []


def test_index_stays_correct_while_it_grows(corpus):
    index = InvertedIndex(tokenize)
    for i, text in enumerate(corpus[:50]):
        index.add(text)
        index.search("w0 w2", 3)  # freezes posting lists that the next add must refresh
        if i % 10 == 9:
            expected = bm25_scan("w0 w2", corpus[:i + 1], tokenize)[:3]
            assert [d for d, _ in index.search("w0 w2", 3)] == [d for d, _ in expected]


def test_ties_at_the_cut_off_go_to_the_earlier_document():
    """Found by the benchmark: equally long documents tie often, and the last places must not be arbitrary."""
    texts = ["rare common"] + ["common filler"] * 200 + ["common rare"]
    index = InvertedIndex(tokenize)
    index.extend(texts)
    for k in (1, 2, 3, 10, 50):
        got = index.search("common rare", k)
        assert [i for i, _ in got] == [0, 201, *range(1, 200)][:k]
        assert [i for i, _ in got] == [i for i, _ in bm25_scan("common rare", texts, tokenize)[:k]]


# ----------------------------------------------------------------------------- vector indexes

def test_exact_index_equals_sorting_everything():
    x, q = clustered(500), clustered(1)[0]
    expected = sorted(((float(s), -i) for i, s in enumerate(x @ q)), reverse=True)[:7]
    assert [i for i, _ in ExactIndex(x).search(q, 7)] == [-i for _, i in expected]
    assert len(ExactIndex(x).search(q, 9999)) == 500


@pytest.fixture(scope="module")
def graph():
    x = clustered(3000)
    index = HNSWIndex(x.shape[1], m=12, ef_construction=80, capacity=16)  # small capacity: exercises growth
    index.extend(x)
    return x, index


def test_hnsw_recall(graph):
    x, index = graph
    exact, queries = ExactIndex(x), clustered(60)
    hit = [len({i for i, _ in index.search(q, 10)} & {i for i, _ in exact.search(q, 10)}) for q in queries]
    assert sum(hit) / 600 >= 0.95
    assert index.search(x[123], 1)[0][0] == 123


def test_hnsw_links_respect_the_degree_bound_and_stay_connected(graph):
    _, index = graph
    for layers in index._links:
        assert len(layers[0]) <= index.m0 and all(len(ls) <= index.m for ls in layers[1:])
    seen, todo = {index._entry}, [index._entry]
    while todo:
        for j in index._links[todo.pop()][0]:
            if j not in seen:
                seen.add(j)
                todo.append(j)
    assert len(seen) >= 0.995 * len(index)  # links are directed, so a stray node is possible, an island is not


@pytest.mark.parametrize("share", [0.9, 0.01])  # collected during the walk / answered by an exact scan
def test_hnsw_filter(graph, monkeypatch, share):
    x, index = graph
    monkeypatch.setattr(HNSWIndex, "EXACT_FILTER_ROWS", 100)
    allowed = RNG.random(len(x)) < share
    q = clustered(1)[0]
    got = index.search(q, 10, allowed)
    assert len(got) == min(10, allowed.sum()) and all(allowed[i] for i, _ in got)
    truth = {i for i, _ in ExactIndex(x).search(q, 10, allowed)}
    assert len({i for i, _ in got} & truth) >= (10 if share < 0.1 else 8)


def test_hnsw_edge_cases():
    empty = HNSWIndex(4)
    assert empty.search([1, 0, 0, 0], 3) == []
    one = HNSWIndex(4)
    one.add([1, 0, 0, 0])
    assert one.search([1, 0, 0, 0], 3) == [(0, 1.0)]
    same = HNSWIndex(4, m=4)
    same.extend(np.tile(np.float32([1, 0, 0, 0]), (50, 1)))  # duplicates: every distance ties
    assert len(same.search([1, 0, 0, 0], 10)) == 10


def test_index_choice_by_size():
    assert isinstance(make_vector_index(clustered(50), ann_min_rows=100), ExactIndex)
    assert isinstance(make_vector_index(clustered(50), ann_min_rows=10), HNSWIndex)


# ----------------------------------------------------------------------------- LRU cache

def test_lru_evicts_the_least_recently_used():
    c = LRUCache(2)
    c.put("a", 1)
    c.put("b", 2)
    assert c.get("a") == 1  # "b" is now the oldest
    c.put("c", 3)
    assert "b" not in c and c.get("a") == 1 and c.get("c") == 3 and len(c) == 2
    assert c.get_or_compute("a", lambda: 99) == 1 and c.get_or_compute("d", lambda: 4) == 4
