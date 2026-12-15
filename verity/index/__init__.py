"""Search indexes implemented from scratch: BM25 over an inverted index, exact and HNSW vector search.

Production retrieval runs on Atlas Search; these serve local development, CI and outages of the search tier, and
are benchmarked against a full scan and Atlas in docs/INDEXING.md.
"""
from .hnsw import HNSWIndex
from .inverted import InvertedIndex
from .vector import ExactIndex, VectorIndex, make_vector_index

__all__ = ["ExactIndex", "HNSWIndex", "InvertedIndex", "VectorIndex", "make_vector_index"]
