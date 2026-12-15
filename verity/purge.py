"""Delete everything stored about one engagement.

One function instead of a runbook with a list of collections, because such lists go stale: the previous one had
missed LangGraph's checkpoints (full agent state, including evidence text) and the evaluation runs. The audit log
is kept on purpose: it records who did what, never content.
"""
from __future__ import annotations

import logging

from . import db, storage
from .config import settings
from .repositories import id_prefix

log = logging.getLogger("verity.purge")


def purge_engagement(engagement_id: str, keep_job: str | None = None) -> dict[str, int]:
    """Returns the number of deleted documents per collection. Safe to repeat after a partial failure."""
    if not storage.ENGAGEMENT_ID.match(engagement_id):
        raise ValueError("invalid engagement id")
    counts: dict[str, int] = {}
    for name in ("sources", "chunks", "memories", "runs", "eval_runs", "answer_cache", "members"):
        counts[name] = getattr(db, name)().delete_many({"engagement_id": engagement_id}).deleted_count
    counts["jobs"] = db.jobs().delete_many({"engagement_id": engagement_id, "_id": {"$ne": keep_job}}).deleted_count
    for name in db.CHECKPOINT_COLLECTIONS:
        counts[name] = db.checkpoints(name).delete_many(
            {"thread_id": {"$regex": id_prefix(engagement_id).pattern}}).deleted_count

    # cached vectors of texts that only this client had
    cache = db.embedding_cache()
    cache.update_many({"engagements": engagement_id}, {"$pull": {"engagements": engagement_id}})
    counts["embedding_cache"] = cache.delete_many({"engagements": []}).deleted_count

    if settings.raw_sources_uri:
        uri = storage.join(settings.raw_sources_uri, engagement_id)
        counts["raw_objects"] = storage.store_for(uri).delete_folder(uri)
    # last: while it exists, a retry after a crash still finds an engagement to purge
    counts["engagements"] = db.engagements().delete_many({"_id": engagement_id}).deleted_count
    log.warning("purged engagement %s: %s", engagement_id, counts, extra={"event": "purge", "counts": counts})
    return counts
