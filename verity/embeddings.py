"""Embedding providers: Vertex AI (gemini-embedding-001) or offline hash embeddings, behind a shared cache."""
from __future__ import annotations

import hashlib
import math
import os
import re
import struct
import threading
from datetime import datetime, timezone
from functools import lru_cache
from typing import Protocol

from . import deadline
from .config import settings
from .lru import LRUCache


class Embedder:
    name: str
    dim: int

    def embed(self, texts: list[str], kind: str = "document", engagement_id: str | None = None) -> list[list[float]]:
        """engagement_id tags cached vectors, so deleting a client's data can also delete their embeddings."""
        raise NotImplementedError


class GeminiEmbedder(Embedder):
    """gemini-embedding-001 via Vertex AI or the Gemini Developer API (see llm/google_client.py)."""
    BATCH = 50

    def __init__(self):
        from .llm.google_client import backend, gemini_client

        self.client = gemini_client()
        self.backend = backend()
        self.name = settings.embedding_model
        self.dim = settings.embedding_dim

    def embed(self, texts, kind="document", engagement_id=None):
        from google.genai import types

        task = "RETRIEVAL_DOCUMENT" if kind == "document" else "RETRIEVAL_QUERY"
        out: list[list[float]] = []
        for i in range(0, len(texts), self.BATCH):
            batch = texts[i:i + self.BATCH]
            # Vertex AI accepts one input per request for gemini-embedding models; the Developer API batches.
            if self.backend == "vertex" and self.name.startswith("gemini-embedding"):
                for t in batch:
                    r = self._call(t, types.EmbedContentConfig(task_type=task, output_dimensionality=self.dim))
                    out.append(_norm(r.embeddings[0].values))
            else:
                r = self._call(batch, types.EmbedContentConfig(task_type=task, output_dimensionality=self.dim))
                out.extend(_norm(e.values) for e in r.embeddings)
        return out

    def _call(self, contents, cfg, attempts: int = 4):
        from google.genai import types

        from .llm.errors import is_network_error, retry_delay, status_code

        for i in range(attempts):
            deadline.check("embedding")
            cfg.http_options = types.HttpOptions(timeout=deadline.cap_timeout_ms(settings.llm_fast_timeout_ms))
            try:
                return self.client.models.embed_content(model=self.name, contents=contents, config=cfg)
            except Exception as e:
                limited = status_code(e) == 429
                transient = limited or (status_code(e) or 0) >= 500 or is_network_error(e)
                if not transient or i == attempts - 1:
                    raise
                wait = min(65.0, retry_delay(e) or 10.0 * (i + 1)) + 1 if limited else 2.0 ** (i + 1)
                deadline.sleep(wait, "the embedding model")


_TOK = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class HashEmbedder(Embedder):
    """Hashed unigrams + bigrams. Lexical only, but deterministic and dependency-free (tests / offline)."""

    def __init__(self, dim: int):
        self.name, self.dim = f"hash-{dim}", dim

    def embed(self, texts, kind="document", engagement_id=None):
        out = []
        for t in texts:
            toks = _TOK.findall(t.lower())
            v = [0.0] * self.dim
            for g in toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:], strict=False)]:
                h = int(hashlib.md5(g.encode(), usedforsecurity=False).hexdigest(), 16)
                v[h % self.dim] += 1.0 if (h >> 64) & 1 else -1.0
            out.append(_norm(v))
        return out


def _norm(v) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cosine(a, b) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))  # inputs are L2-normalised


class VectorStore(Protocol):
    """Persistent key -> vector storage behind CachedEmbedder."""

    def get_many(self, keys: list[str]) -> dict[str, list[float]]: ...

    def put_many(self, items: dict[str, list[float]], engagement_id: str | None) -> None: ...


class SqliteVectorStore:
    """One machine, one file. For laptops and CI; on Cloud Run the disk is RAM, use MongoVectorStore there."""

    def __init__(self, path: str):
        import sqlite3

        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.execute("CREATE TABLE IF NOT EXISTS emb (k TEXT PRIMARY KEY, v TEXT)")
        self._lock = threading.Lock()

    def get_many(self, keys):
        import json

        found: dict[str, list[float]] = {}
        with self._lock:
            for i in range(0, len(keys), 500):
                part = keys[i:i + 500]
                q = f"SELECT k, v FROM emb WHERE k IN ({','.join('?' * len(part))})"  # noqa: S608 - placeholders only
                found.update({k: json.loads(v) for k, v in self._db.execute(q, part).fetchall()})
        return found

    def put_many(self, items, engagement_id):
        import json

        with self._lock:
            self._db.executemany("INSERT OR REPLACE INTO emb VALUES (?, ?)",
                                 [(k, json.dumps(v)) for k, v in items.items()])
            self._db.commit()


class MongoVectorStore:
    """Shared by every instance, bounded by a TTL index. Vectors are packed as float32 (3 KB for 768 dims).
    `engagements` lists which clients' texts produced the vector: purging a client removes its tag and deletes
    vectors no other client uses (see verity/purge.py)."""

    def get_many(self, keys):
        from . import db

        out = {}
        for i in range(0, len(keys), 1000):
            for d in db.embedding_cache().find({"_id": {"$in": keys[i:i + 1000]}}, {"v": 1}):
                out[d["_id"]] = list(struct.unpack(f"<{len(d['v']) // 4}f", d["v"]))
        return out

    def put_many(self, items, engagement_id):
        from pymongo import UpdateOne

        from . import db

        now = datetime.now(timezone.utc)
        tag = {"$addToSet": {"engagements": engagement_id}} if engagement_id else {}
        ops = [UpdateOne({"_id": k}, {"$set": {"v": struct.pack(f"<{len(v)}f", *v), "created_at": now}, **tag},
                         upsert=True) for k, v in items.items()]
        if ops:
            db.embedding_cache().bulk_write(ops, ordered=False)

    @staticmethod
    def tag(keys: list[str], engagement_id: str) -> None:
        from . import db

        db.embedding_cache().update_many({"_id": {"$in": keys}}, {"$addToSet": {"engagements": engagement_id}})


class CachedEmbedder(Embedder):
    """Content-addressed embedding cache in front of a paid, quota-limited embedder (decorator pattern).
    Key = sha256(model, dims, task, text). Re-ingesting unchanged content or re-running evals costs 0 calls."""

    def __init__(self, inner: Embedder, store: VectorStore):
        self.inner, self.name, self.dim, self.store = inner, inner.name, inner.dim, store
        self.hits = self.misses = 0

    def _key(self, text: str, kind: str) -> str:
        return hashlib.sha256(f"{self.name}|{self.dim}|{kind}|{text}".encode()).hexdigest()

    def embed(self, texts, kind="document", engagement_id=None):
        keys = [self._key(t, kind) for t in texts]
        found = self.store.get_many(list(dict.fromkeys(keys)))
        missing = [i for i, k in enumerate(keys) if k not in found]
        self.hits += len(texts) - len(missing)
        self.misses += len(missing)
        if missing:
            vecs = self.inner.embed([texts[i] for i in missing], kind=kind, engagement_id=engagement_id)
            new = {keys[i]: v for i, v in zip(missing, vecs, strict=True)}
            self.store.put_many(new, engagement_id)
            found.update(new)
        if engagement_id and isinstance(self.store, MongoVectorStore) and len(missing) < len(texts):
            self.store.tag([k for k in keys if k in found], engagement_id)  # shared text, now used here too
        return [found[k] for k in keys]


@lru_cache(maxsize=1)
def get_embedder() -> Embedder:
    if settings.embedding_provider == "hash":
        return HashEmbedder(settings.embedding_dim)  # cheaper to compute than to look up
    if settings.embedding_provider in ("gemini", "vertex"):
        inner = GeminiEmbedder()
        if settings.embedding_cache == "mongo":
            return CachedEmbedder(inner, MongoVectorStore())
        if settings.embedding_cache == "sqlite" and settings.embedding_cache_path:
            return CachedEmbedder(inner, SqliteVectorStore(settings.embedding_cache_path))
        return inner
    raise ValueError(f"unknown EMBEDDING_PROVIDER {settings.embedding_provider!r} (gemini | vertex | hash)")


# In-process L1 in front of the shared cache: repeated questions cost no round trip.
_query_vectors: LRUCache[tuple[str, str], list[float]] = LRUCache(5000)


def embed_query(text: str, engagement_id: str | None = None) -> list[float]:
    """Query embeddings are cached (same question -> same vector), which saves latency and quota in evaluation
    loops and repeated searches."""
    e = get_embedder()
    return _query_vectors.get_or_compute(
        (e.name, text), lambda: e.embed([text], kind="query", engagement_id=engagement_id)[0])
