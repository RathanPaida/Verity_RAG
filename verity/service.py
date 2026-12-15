"""Application service: semantic cache -> agent graph inside a traced Run -> persist result."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from pymongo.errors import OperationFailure

from . import db
from .agents.graph import graph
from .config import settings
from .deadline import deadline
from .embeddings import cosine, embed_query
from .observability.tracing import start_run
from .repositories import Repositories, get_repos
from .retrieval.hybrid import backends

log = logging.getLogger("verity.service")

_RESULT_KEYS = ("status", "answer", "citations", "conflicts", "discovery", "plan", "verification", "tool_log",
                "retrieval_backends")
_LOCAL_SCAN_LIMIT = 200  # newest cached answers compared one by one when there is no vector index (development)


def _filters_key(filters: dict | None) -> str:
    """Filters as one token, so the vector index can pre-filter on them."""
    return hashlib.sha256(json.dumps(filters or {}, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _cache_lookup(engagement_id: str, qvec: list[float], fingerprint: str, filters: dict | None) -> dict | None:
    """The most similar earlier question with the same corpus and filters, if it is similar enough. Served by a
    vector index: O(log n) in the number of cached answers instead of comparing with each of them."""
    if settings.cache_ttl_hours <= 0:
        return None
    match = {"engagement_id": engagement_id, "fingerprint": fingerprint, "filters_key": _filters_key(filters)}
    try:
        found = [(d, 2 * d["score"] - 1) for d in db.answer_cache().aggregate([  # Atlas scores are (1 + cos) / 2
            {"$vectorSearch": {"index": db.ANSWER_CACHE_INDEX, "path": "embedding", "queryVector": qvec,
                               "numCandidates": 50, "limit": 1, "filter": match}},
            {"$project": {"embedding": 0}},
            {"$addFields": {"score": {"$meta": "vectorSearchScore"}}}])]
    except OperationFailure as e:
        if not settings.allow_search_fallback:  # the cache saves money, it is not needed for an answer
            log.error("answer cache lookup failed: %s", e, extra={"event": "search_unavailable", "leg": "cache"})
            return None
        found = [(d, cosine(qvec, d["embedding"])) for d in
                 db.answer_cache().find(match).sort("created_at", -1).limit(_LOCAL_SCAN_LIMIT)]
    if not found:
        return None
    best, sim = max(found, key=lambda x: x[1])
    expired = best["created_at"] < datetime.now(timezone.utc) - timedelta(hours=settings.cache_ttl_hours)
    if sim < settings.cache_min_similarity or expired:  # the TTL monitor runs once a minute
        return None
    return {**best["result"], "cache": {"hit": True, "similarity": round(sim, 4), "cached_question": best["question"],
                                        "original_run_id": best["result"]["run_id"]}}


def ask(question: str, engagement_id: str, user_id: str = "analyst", filters: dict | None = None,
        use_cache: bool = True, repos: Repositories | None = None) -> dict:
    """Answer one question within the request's time budget. Raises DeadlineExceeded, LLMError or
    SearchUnavailable; runs that fail are stored as well, because their tokens were spent too."""
    repos = repos or get_repos()
    with deadline(settings.request_deadline_s):
        fingerprint = repos.engagements.version_key(engagement_id)  # O(1); changes with every source or memory
        qvec = None
        if use_cache:
            qvec = embed_query(question, engagement_id)
            hit = _cache_lookup(engagement_id, qvec, fingerprint, filters)
            if hit:
                hit["metrics"] = {**hit["metrics"], "latency_ms": 0.0, "cost_usd": 0.0, "llm_calls": 0}
                return hit

        with start_run(question, engagement_id) as run:
            try:
                state = graph().invoke(
                    {"run_id": run.run_id, "question": question, "engagement_id": engagement_id, "user_id": user_id,
                     "filters": filters or {}},
                    # checkpoints are namespaced by engagement, so a client's data can be found and deleted
                    config={"configurable": {"thread_id": f"{engagement_id}:{run.run_id}"}, "recursion_limit": 25},
                )
            except Exception as e:
                repos.runs.save({**run.to_doc(), "user_id": user_id, "status": "error",
                                 "error": f"{type(e).__name__}: {e}"[:500]})
                raise
            doc = run.to_doc()

    result = {
        "run_id": run.run_id,
        "status": state.get("status"),
        "answer": state.get("answer"),
        "citations": state.get("citations", []),
        "conflicts": state.get("conflicts", []),
        "discovery": state.get("discovery", []),
        "plan": state.get("plan", []),
        "memories_used": state.get("memories", []),
        "verification": state.get("verification", {}),
        "tool_log": state.get("tool_log", []),
        "evidence_count": len(state.get("evidence") or {}),
        "retrieval_backends": backends(),
        "metrics": doc["totals"],
        "spans": doc["spans"],
        "cache": {"hit": False},
    }
    repos.runs.save({**doc, **{k: result[k] for k in _RESULT_KEYS}, "user_id": user_id})
    if use_cache and result["status"] == "answered":
        db.answer_cache().insert_one({"engagement_id": engagement_id, "question": question, "embedding": qvec,
                                      "fingerprint": fingerprint, "filters_key": _filters_key(filters),
                                      "result": result, "created_at": datetime.now(timezone.utc)})
    return result
