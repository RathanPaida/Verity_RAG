"""Engagement memory: analyst preferences, client statements, finding feedback, decisions.

Memories are recalled into the Supervisor/Writer prompts so they visibly change the next brief.
Lifecycle: create -> (supersede via correct) -> soft delete; optional TTL through `expires_at`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from pymongo.errors import OperationFailure

from .. import db
from ..config import settings
from ..embeddings import cosine, embed_query, get_embedder
from ..repositories import get_repos
from ..security import is_off_record, redact

log = logging.getLogger("verity.memory")

TYPES = ["preference", "client_statement", "finding_feedback", "decision", "constraint"]


def remember(engagement_id: str, user_id: str, type: str, content: str, ttl_days: float | None = None,
             supersedes: str | None = None) -> dict:
    if type not in TYPES:
        raise ValueError(f"type must be one of {TYPES}")
    if is_off_record(content):  # consent: explicitly off-the-record statements are never persisted
        raise ValueError("statement is marked off the record and was not stored")
    repo = get_repos().memories
    if supersedes and not repo.exists(engagement_id, supersedes):
        raise ValueError("the memory to supersede does not exist in this engagement")
    clean, findings = redact(content)
    now = datetime.now(timezone.utc)
    doc = {"engagement_id": engagement_id, "owner_id": user_id, "type": type, "content": clean,
           "embedding": get_embedder().embed([clean], engagement_id=engagement_id)[0],
           "status": "active", "privacy_findings": findings,
           "created_at": now, "supersedes": ObjectId(supersedes) if supersedes else None}
    if ttl_days:
        doc["expires_at"] = now + timedelta(days=ttl_days)
    doc["_id"] = db.memories().insert_one(doc).inserted_id
    if supersedes:
        repo.set_status(engagement_id, supersedes, "superseded", superseded_by=doc["_id"])
    get_repos().engagements.bump(engagement_id)  # cached answers were written without this memory
    return _public(doc)


def forget(engagement_id: str, memory_id: str) -> bool:
    """Soft-delete a memory. False when this engagement has no such memory."""
    done = get_repos().memories.set_status(engagement_id, memory_id, "deleted")
    if done:
        get_repos().engagements.bump(engagement_id)
    return done


def recall(engagement_id: str, query: str, k: int = 5, min_score: float = 0.55) -> list[dict]:
    qv = embed_query(query, engagement_id)
    filt = {"$and": [{"engagement_id": engagement_id}, {"status": "active"}]}
    try:
        docs = list(db.memories().aggregate([
            {"$vectorSearch": {"index": "memories_vector", "path": "embedding", "queryVector": qv,
                               "numCandidates": 100, "limit": k, "filter": filt}},
            {"$addFields": {"score": {"$meta": "vectorSearchScore"}}}]))
    except OperationFailure:
        if not settings.allow_search_fallback:  # standing preferences still apply below; ranking needs the index
            log.error("memory search unavailable", extra={"event": "search_unavailable", "leg": "memory"})
        docs = [{**d, "score": (1 + cosine(qv, d["embedding"])) / 2}
                for d in db.memories().find(filt) if d.get("embedding")]
        docs.sort(key=lambda d: d["score"], reverse=True)
    now = datetime.now(timezone.utc)
    out = []
    for d in docs[:k]:
        exp = d.get("expires_at")
        if exp and (exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)) < now:
            continue
        # constraints & preferences always apply; others need semantic relevance
        if d["type"] in ("constraint", "preference") or d["score"] >= min_score:
            out.append(_public(d))
    # standing preferences/constraints even when not similar
    seen = {m["id"] for m in out}
    for d in db.memories().find({"engagement_id": engagement_id, "status": "active",
                                 "type": {"$in": ["preference", "constraint"]}}).limit(5):
        if str(d["_id"]) not in seen:
            out.append(_public(d))
    return out


def _public(d: dict) -> dict:
    return {"id": str(d["_id"]), "type": d["type"], "content": d["content"], "owner_id": d.get("owner_id"),
            "score": round(d.get("score", 0), 3), "created_at": d.get("created_at")}
