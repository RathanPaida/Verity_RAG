"""MongoDB collections, transactions and index management (vector + Atlas Search + TTL + regular)."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from functools import lru_cache
from typing import Any

from pymongo import ASCENDING, MongoClient
from pymongo.errors import OperationFailure
from pymongo.operations import SearchIndexModel

from .config import settings

log = logging.getLogger("verity.db")


def is_mock() -> bool:
    """MONGODB_URI=mongomock:// runs the whole app in-memory (demo/CI without Atlas)."""
    return settings.mongodb_uri.startswith("mongomock://")


class NoSearchProxy:
    """Collection proxy for deployments without Atlas Search: $vectorSearch/$search raise OperationFailure,
    which makes the retrieval layer use its Python fallbacks."""

    def __init__(self, coll):
        self._c = coll

    def aggregate(self, pipeline, *a, **k):
        if pipeline and ("$vectorSearch" in pipeline[0] or "$search" in pipeline[0]):
            raise OperationFailure("search indexes are not available on this deployment")
        return self._c.aggregate(pipeline, *a, **k)

    def __getattr__(self, name):
        return getattr(self._c, name)


@lru_cache(maxsize=1)
def client():
    if is_mock():
        import mongomock

        return mongomock.MongoClient(tz_aware=True)
    return MongoClient(settings.mongodb_uri, appname="verity", tz_aware=True, retryWrites=True,
                       serverSelectionTimeoutMS=settings.mongo_timeout_ms, maxPoolSize=settings.mongo_max_pool)


def ping() -> float:
    """Round-trip to the primary in ms (readiness probe). Raises on failure."""
    t0 = time.perf_counter()
    client().admin.command("ping")
    return round((time.perf_counter() - t0) * 1000, 1)


def close() -> None:
    if client.cache_info().currsize:
        client().close()
        client.cache_clear()


def _db():
    return client()[settings.mongodb_db]


def _coll(name: str):
    c = _db()[name]
    return NoSearchProxy(c) if is_mock() else c


def sources():
    return _coll("sources")


def chunks():
    return _coll("chunks")


def memories():
    return _coll("memories")


def runs():
    return _coll("runs")


def eval_runs():
    return _coll("eval_runs")


def answer_cache():
    return _coll("answer_cache")


def engagements():
    return _coll("engagements")


def members():
    return _coll("engagement_members")


def audit():
    return _coll("audit")


def jobs():
    return _coll("jobs")


def embedding_cache():
    return _coll("embedding_cache")


def rate_limits():
    return _coll("rate_limits")


def model_cooldowns():
    return _coll("model_cooldowns")


# LangGraph's MongoDBSaver defaults; state documents contain evidence text, so data deletion must reach them
CHECKPOINT_COLLECTIONS = ("checkpoints", "checkpoint_writes")


def checkpoints(name: str):
    return _coll(name)


COLLECTIONS = ("sources", "chunks", "memories", "runs", "eval_runs", "answer_cache", "engagements",
               "engagement_members", "audit", "jobs", "embedding_cache", "rate_limits", "model_cooldowns")


# ----------------------------------------------------------------------------- transactions

@lru_cache(maxsize=1)
def _replica_set(_client_id: int) -> bool:
    hello = client().admin.command("hello")
    return bool(hello.get("setName")) or hello.get("msg") == "isdbgrid"


def in_transaction(fn: Callable[[Any], None]) -> bool:
    """Run fn(session) atomically. Multi-document transactions need a replica set (Atlas always is one;
    mongodb-atlas-local is a single-node one). Without it fn runs once with session=None and the caller orders
    its writes so that a crash between them is harmless. Returns whether a transaction was used."""
    if is_mock() or not _replica_set(id(client())):
        fn(None)
        return False
    with client().start_session() as session:
        session.with_transaction(fn)
    return True


FILTER_FIELDS = ["engagement_id", "kind", "owner", "doc_date", "source_id", "status"]
ANSWER_CACHE_INDEX = "answer_cache_vector"


def vector_index_def(dim: int) -> dict:
    return {"fields": [{"type": "vector", "path": "embedding", "numDimensions": dim, "similarity": "cosine"}]
            + [{"type": "filter", "path": f} for f in FILTER_FIELDS]}


TEXT_INDEX_DEF = {
    "analyzer": "lucene.english",
    "mappings": {
        "dynamic": False,
        "fields": {
            "text": {"type": "string"},
            "title": {"type": "string"},
            "section_path": {"type": "string"},
            "engagement_id": {"type": "token"},
            "kind": {"type": "token"},
            "owner": {"type": "token"},
            "source_id": {"type": "token"},
            "status": {"type": "token"},
            "doc_date": {"type": "date"},
        },
    },
}

def _vector_def(dim: int, *filters: str) -> dict:
    return {"fields": [{"type": "vector", "path": "embedding", "numDimensions": dim, "similarity": "cosine"}]
            + [{"type": "filter", "path": f} for f in filters]}


def search_index_specs(dim: int) -> list[tuple[Callable, str, str, dict]]:
    """(collection accessor, index name, type, definition) for every Atlas Search / Vector Search index."""
    return [(chunks, settings.vector_index, "vectorSearch", vector_index_def(dim)),
            (chunks, settings.text_index, "search", TEXT_INDEX_DEF),
            (memories, "memories_vector", "vectorSearch", _vector_def(dim, "engagement_id", "status")),
            (answer_cache, ANSWER_CACHE_INDEX, "vectorSearch",
             _vector_def(dim, "engagement_id", "fingerprint", "filters_key"))]


# Retrieval is wrong without these; the memory and answer-cache indexes only cost quality or money.
REQUIRED_SEARCH_INDEXES = (("chunks", "chunks_vector"), ("chunks", "chunks_text"))
_index_status: tuple[float, list[str]] = (0.0, [])


def missing_search_indexes(max_age_s: float = 30.0) -> list[str]:
    """Required search indexes that are missing or still building. A query against a missing index does not
    raise on Atlas, it returns nothing, so only this check can tell "no matches" from "no index". Cached."""
    global _index_status
    checked_at, missing = _index_status
    if time.monotonic() - checked_at < max_age_s and checked_at:
        return missing
    missing = []
    if not is_mock():
        for coll_name, index in REQUIRED_SEARCH_INDEXES:
            try:
                ready = {i["name"] for i in _coll(coll_name).list_search_indexes() if i.get("queryable")}
            except OperationFailure:  # not an Atlas deployment
                ready = set()
            if index not in ready:
                missing.append(f"{coll_name}.{index}")
    _index_status = (time.monotonic(), missing)
    return missing


def _ensure_search_index(coll, name: str, kind: str, definition: dict, log) -> None:
    existing = {i["name"] for i in coll.list_search_indexes()}
    if name in existing:
        coll.update_search_index(name, definition)
        log(f"updated {kind} index {coll.name}.{name}")
    else:
        coll.create_search_index(SearchIndexModel(definition=definition, name=name, type=kind))
        log(f"created {kind} index {coll.name}.{name}")


def ensure_indexes(dim: int, wait: bool = True, log=print) -> None:
    d = _db()
    existing = set(d.list_collection_names())
    for name in COLLECTIONS:
        if name not in existing:
            d.create_collection(name)

    sources().create_index([("engagement_id", 1), ("source_key", 1), ("version", 1)], unique=True)
    chunks().create_index([("engagement_id", 1), ("kind", 1), ("fields.service", 1)])
    chunks().create_index([("source_id", 1), ("chunk_index", 1)])
    memories().create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    runs().create_index([("created_at", ASCENDING)], expireAfterSeconds=30 * 86400)
    runs().create_index([("engagement_id", 1), ("created_at", -1)])
    answer_cache().create_index([("created_at", ASCENDING)],
                                expireAfterSeconds=max(1, int(settings.cache_ttl_hours * 3600)))
    answer_cache().create_index([("engagement_id", 1), ("fingerprint", 1)])
    members().create_index([("user_id", 1)])
    members().create_index([("engagement_id", 1)])
    audit().create_index([("ts", ASCENDING)], expireAfterSeconds=400 * 86400)
    audit().create_index([("engagement_id", 1), ("ts", -1)])
    jobs().create_index([("created_at", ASCENDING)], expireAfterSeconds=7 * 86400)
    jobs().create_index([("engagement_id", 1), ("created_at", -1)])
    jobs().create_index([("idempotency_key", 1)], unique=True,
                        partialFilterExpression={"idempotency_key": {"$type": "string"}})
    embedding_cache().create_index([("created_at", ASCENDING)],
                                   expireAfterSeconds=settings.embedding_cache_ttl_days * 86400)
    embedding_cache().create_index([("engagements", 1)])
    rate_limits().create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    model_cooldowns().create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    log("regular + TTL indexes ok")
    if is_mock():
        log("mongomock: skipping search indexes (Python fallbacks will be used)")
        return

    specs = search_index_specs(dim)
    try:
        for coll, name, kind, definition in specs:
            _ensure_search_index(coll(), name, kind, definition, log)
    except OperationFailure as e:
        log(f"!! search indexes unavailable ({e.details.get('errmsg', e) if e.details else e}). "
            "Use Atlas or mongodb/mongodb-atlas-local; Python fallbacks will be used.")
        return

    if wait:
        for _ in range(120):
            states = [i.get("queryable") for c in (chunks(), memories(), answer_cache())
                      for i in c.list_search_indexes()]
            if len(states) >= len(specs) and all(states):
                log("all search indexes queryable")
                return
            time.sleep(2)
        log("!! search indexes still building; fallbacks will be used until ready")
