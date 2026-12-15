"""Repository layer: the only way the API, the job runner and the purge reach documents by ID.

Every lookup takes the engagement as a required argument and puts it in the query, so an ID from another
client behaves exactly like an ID that does not exist. `Repositories` bundles them for injection
(`Depends(get_repos)` in the API, a plain argument elsewhere).
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from . import db

ROLES = ("viewer", "analyst", "owner")  # each role includes the ones before it


def now() -> datetime:
    return datetime.now(timezone.utc)


class EngagementRepository:
    """One document per client engagement. `epoch` + `corpus_version` identify a corpus state in O(1): every
    ingestion or memory change increments the version, which invalidates cached answers and local indexes."""

    def ensure(self, engagement_id: str, created_by: str | None = None) -> dict:
        db.engagements().update_one({"_id": engagement_id}, {"$setOnInsert": {
            "epoch": uuid.uuid4().hex[:8], "corpus_version": 0, "created_at": now(), "created_by": created_by}},
            upsert=True)
        return db.engagements().find_one({"_id": engagement_id})

    def bump(self, engagement_id: str, session: Any = None) -> None:
        self.ensure(engagement_id)
        kw = {"session": session} if session else {}
        db.engagements().update_one({"_id": engagement_id}, {"$inc": {"corpus_version": 1}}, **kw)

    def version_key(self, engagement_id: str) -> str:
        doc = db.engagements().find_one({"_id": engagement_id}, {"epoch": 1, "corpus_version": 1}) \
            or self.ensure(engagement_id)
        return f"{doc['epoch']}:{doc['corpus_version']}"

    def all_ids(self) -> list[str]:
        ids = {d["_id"] for d in db.engagements().find({}, {"_id": 1})}
        return sorted(ids | set(db.sources().distinct("engagement_id")))  # data ingested before this collection


class MemberRepository:
    """Access-control list: which people may see which engagement, and what they may do there."""

    def role_of(self, engagement_id: str, user_id: str) -> str | None:
        doc = db.members().find_one({"_id": f"{engagement_id}|{user_id}"}, {"role": 1})
        return doc["role"] if doc else None

    def engagements_of(self, user_id: str) -> list[str]:
        return sorted(d["engagement_id"] for d in db.members().find({"user_id": user_id}, {"engagement_id": 1}))

    def list(self, engagement_id: str) -> list[dict]:
        return list(db.members().find({"engagement_id": engagement_id}).sort("user_id", 1))

    def set(self, engagement_id: str, user_id: str, role: str, by: str) -> dict:
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}")
        doc = {"engagement_id": engagement_id, "user_id": user_id, "role": role, "granted_by": by, "granted_at": now()}
        db.members().replace_one({"_id": f"{engagement_id}|{user_id}"}, doc, upsert=True)
        return doc

    def remove(self, engagement_id: str, user_id: str) -> bool:
        return db.members().delete_one({"_id": f"{engagement_id}|{user_id}"}).deleted_count > 0


class SourceRepository:
    def list(self, engagement_id: str, status: str | None = "active", limit: int = 500) -> list[dict]:
        q: dict = {"engagement_id": engagement_id} | ({"status": status} if status else {})
        return list(db.sources().find(q, {"raw_text": 0}).sort("ingested_at", -1).limit(limit))

    def get(self, engagement_id: str, source_id: str) -> dict | None:
        return db.sources().find_one({"_id": source_id, "engagement_id": engagement_id})


class ChunkRepository:
    def get(self, engagement_id: str, chunk_id: str) -> dict | None:
        return db.chunks().find_one({"_id": chunk_id, "engagement_id": engagement_id}, {"embedding": 0})

    def neighbours(self, engagement_id: str, chunk_id: str, window: int = 1) -> list[dict]:
        scope = {"engagement_id": engagement_id, "status": "active"}
        c = db.chunks().find_one({"_id": chunk_id, **scope}, {"source_id": 1, "chunk_index": 1})
        if not c:
            return []
        return list(db.chunks().find({**scope, "source_id": c["source_id"], "chunk_index": {
            "$gte": c["chunk_index"] - window, "$lte": c["chunk_index"] + window}}, {"embedding": 0})
            .sort("chunk_index", 1))


class RunRepository:
    def save(self, doc: dict) -> None:
        db.runs().replace_one({"_id": doc["_id"]}, doc, upsert=True)

    def list(self, engagement_id: str, limit: int = 20) -> list[dict]:
        return list(db.runs().find({"engagement_id": engagement_id},
                                   {"question": 1, "status": 1, "totals": 1, "created_at": 1})
                    .sort("created_at", -1).limit(limit))

    def get(self, engagement_id: str, run_id: str) -> dict | None:
        return db.runs().find_one({"_id": run_id, "engagement_id": engagement_id})


class MemoryRepository:
    def list(self, engagement_id: str, status: str | None = "active", limit: int = 500) -> list[dict]:
        q: dict = {"engagement_id": engagement_id} | ({"status": status} if status else {})
        return list(db.memories().find(q, {"embedding": 0}).sort("created_at", -1).limit(limit))

    def exists(self, engagement_id: str, memory_id: str) -> bool:
        return ObjectId.is_valid(memory_id) and db.memories().count_documents(
            {"_id": ObjectId(memory_id), "engagement_id": engagement_id}, limit=1) > 0

    def set_status(self, engagement_id: str, memory_id: str, status: str, **extra: Any) -> bool:
        """Retire a memory. False when it does not exist in this engagement."""
        if not ObjectId.is_valid(memory_id):
            return False
        return db.memories().update_one(
            {"_id": ObjectId(memory_id), "engagement_id": engagement_id},
            {"$set": {"status": status, **extra}, "$unset": {"embedding": ""}}).matched_count > 0


class AuditRepository:
    """Append-only record of who touched which client's data. Never stores content, only identifiers."""

    def record(self, user_id: str, action: str, engagement_id: str | None, target: str | None = None,
               request_id: str | None = None, **extra: Any) -> None:
        db.audit().insert_one({"ts": now(), "user_id": user_id, "action": action, "engagement_id": engagement_id,
                               "target": target, "request_id": request_id, **extra})

    def list(self, engagement_id: str, limit: int = 100) -> list[dict]:
        return list(db.audit().find({"engagement_id": engagement_id}).sort("ts", -1).limit(limit))


TERMINAL = ("succeeded", "failed")


class JobRepository:
    """Background jobs. `claim` is the idempotency point: a job runs once no matter how often it is delivered."""

    MAX_EVENTS = 300

    def create(self, job: dict) -> tuple[dict, bool]:
        """Insert, or return the existing job with the same idempotency key. (job, created)"""
        try:
            db.jobs().insert_one(job)
            return job, True
        except DuplicateKeyError:
            return db.jobs().find_one({"idempotency_key": job["idempotency_key"]}), False

    def get(self, engagement_id: str | None, job_id: str) -> dict | None:
        q: dict = {"_id": job_id} | ({"engagement_id": engagement_id} if engagement_id is not None else {})
        return db.jobs().find_one(q)

    def progress(self, engagement_id: str, job_id: str) -> dict | None:
        """Status and events only; polled while a job is streamed."""
        return db.jobs().find_one({"_id": job_id, "engagement_id": engagement_id},
                                  {"status": 1, "error": 1, "events": 1})

    def list(self, engagement_id: str, limit: int = 20) -> list[dict]:
        return list(db.jobs().find({"engagement_id": engagement_id}, {"result": 0, "events": 0, "params": 0})
                    .sort("created_at", -1).limit(limit))

    def claim(self, job_id: str, worker: str, lease_until: datetime) -> dict | None:
        """Take a queued job, or one whose worker died (its lease ran out). None = someone else has it or it is
        finished, so the caller acknowledges the delivery without doing anything."""
        return db.jobs().find_one_and_update(
            {"_id": job_id, "$or": [{"status": "queued"}, {"status": "running", "lease_until": {"$lt": now()}}]},
            {"$set": {"status": "running", "worker": worker, "lease_until": lease_until, "updated_at": now()},
             "$inc": {"attempts": 1}},
            return_document=ReturnDocument.AFTER)

    def finish(self, job_id: str, worker: str, status: str, result: dict | None = None,
               error: str | None = None) -> bool:
        """Only the worker holding the lease may finish a job; a stalled worker that wakes up late is ignored."""
        return db.jobs().update_one(
            {"_id": job_id, "worker": worker, "status": "running"},
            {"$set": {"status": status, "result": result, "error": error, "updated_at": now(),
                      "finished_at": now() if status in TERMINAL else None}}).matched_count > 0

    def release(self, job_id: str, worker: str, error: str) -> None:
        """Put a job back in the queue after a transient failure."""
        db.jobs().update_one({"_id": job_id, "worker": worker, "status": "running"},
                             {"$set": {"status": "queued", "error": error, "updated_at": now()}})

    def add_event(self, job_id: str, event: dict) -> None:
        db.jobs().update_one({"_id": job_id}, {"$push": {"events": {"$each": [event], "$slice": -self.MAX_EVENTS}}})


@dataclass(frozen=True)
class Repositories:
    engagements: EngagementRepository = field(default_factory=EngagementRepository)
    members: MemberRepository = field(default_factory=MemberRepository)
    sources: SourceRepository = field(default_factory=SourceRepository)
    chunks: ChunkRepository = field(default_factory=ChunkRepository)
    runs: RunRepository = field(default_factory=RunRepository)
    memories: MemoryRepository = field(default_factory=MemoryRepository)
    audit: AuditRepository = field(default_factory=AuditRepository)
    jobs: JobRepository = field(default_factory=JobRepository)


_default = Repositories()


def get_repos() -> Repositories:
    """FastAPI dependency; override in tests with app.dependency_overrides[get_repos]."""
    return _default


def id_prefix(engagement_id: str) -> re.Pattern:
    """Matches IDs namespaced by engagement (`acme:...`)."""
    return re.compile(f"^{re.escape(engagement_id)}:")
