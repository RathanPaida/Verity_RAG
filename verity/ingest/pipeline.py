"""Ingestion pipeline: load -> redact -> dedupe/version -> chunk -> embed -> stage -> activate.

A new version is written with status "pending" (invisible to retrieval) and then swapped in: activate new +
supersede old, in one transaction on a replica set. Until the swap commits, the previous version keeps serving,
so a worker killed at any point leaves the engagement either on the old version or on the new one, never on
neither. Leftover pending documents are cleaned up by the next ingestion of the same source.

Concurrent ingestions of one source: identical content is stored once (the others report "in_progress"), and of
different contents the later version wins, whichever worker finishes first.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pymongo.errors import DuplicateKeyError

from .. import db, storage
from ..config import settings
from ..embeddings import get_embedder
from ..observability.tracing import span
from ..repositories import get_repos
from ..security import redact, redact_records
from .chunker import chunk_records, chunk_text
from .loaders import Document, load_file, load_folder

log = logging.getLogger("verity.ingest")

# "pending" lasts only for two database writes (embedding happens before), so after this its worker is dead
STALE_PENDING = timedelta(minutes=2)


def _hash(doc: Document) -> str:
    payload = doc.text if doc.records is None else json.dumps(doc.records, default=str, sort_keys=True)
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def _redact(doc: Document) -> list[str]:
    """Everything stored or embedded is redacted: document text and every string value of structured rows."""
    if doc.records is not None:
        doc.records, findings = redact_records(doc.records)
        return findings
    doc.text, findings = redact(doc.text)
    return findings


def _drop_pending(engagement_id: str, source_key: str, older_than: datetime) -> None:
    stale = [s["_id"] for s in db.sources().find(
        {"engagement_id": engagement_id, "source_key": source_key, "status": "pending",
         "ingested_at": {"$lt": older_than}}, {"_id": 1})]
    for source_id in stale:
        log.warning("removing abandoned ingestion %s", source_id)
        _discard(source_id)


def _discard(source_id: str) -> None:
    db.chunks().delete_many({"source_id": source_id, "status": "pending"})
    db.sources().delete_one({"_id": source_id, "status": "pending"})


def _activate(engagement_id: str, source_key: str, source_id: str, version: int) -> bool:
    """Make source_id the live version, unless a newer one went live first. True when done in a transaction:
    two swaps conflict on the engagement document, so the driver retries one and it sees the other's result.

    Without transactions the new version goes live before the old one is retired: a crash in between leaves a
    moment of duplicate passages, never a missing document."""
    prefix = re.compile(f"^{re.escape(engagement_id)}:{re.escape(source_key)}@")

    def swap(session: Any) -> None:
        kw = {"session": session} if session else {}
        new = {"source_id": source_id, "status": "pending"}
        old = {"engagement_id": engagement_id, "status": "active", "source_id": {"$regex": prefix, "$ne": source_id}}
        newer = db.sources().find_one({"engagement_id": engagement_id, "source_key": source_key, "status": "active",
                                       "version": {"$gt": version}}, {"_id": 1}, **kw)
        state = {"$set": {"status": "superseded" if newer else "active"}}
        db.chunks().update_many(new, state, **kw)
        db.sources().update_one({"_id": source_id}, state, **kw)
        if newer:
            return
        db.chunks().update_many(old, {"$set": {"status": "superseded"}}, **kw)
        db.sources().update_many({"engagement_id": engagement_id, "source_key": source_key, "status": "active",
                                  "_id": {"$ne": source_id}}, {"$set": {"status": "superseded"}}, **kw)
        get_repos().engagements.bump(engagement_id, session=session)

    return db.in_transaction(swap)


def _in_progress(source_id: str) -> dict:
    return {"source_id": source_id, "status": "in_progress", "chunks": 0}


def ingest_document(doc: Document, engagement_id: str) -> dict:
    now = datetime.now(timezone.utc)
    findings = _redact(doc)
    content_hash = _hash(doc)
    versions = {"engagement_id": engagement_id, "source_key": doc.source_key}

    live = db.sources().find_one({**versions, "status": "active"}, sort=[("version", -1)])
    if live and live["content_hash"] == content_hash:
        return {"source_id": live["_id"], "status": "unchanged", "chunks": live["chunk_count"]}
    _drop_pending(engagement_id, doc.source_key, older_than=now - STALE_PENDING)
    newest = db.sources().find_one(versions, {"version": 1, "status": 1, "content_hash": 1}, sort=[("version", -1)])
    if newest and newest["content_hash"] == content_hash and newest["status"] in ("pending", "active"):
        return _in_progress(newest["_id"])  # another worker got here first with the same content
    version = (newest["version"] + 1) if newest else 1
    # ids are scoped per engagement so two clients can import files with the same name
    source_id = f"{engagement_id}:{doc.source_key}@v{version}"

    pieces = chunk_records(doc.records, doc.title) if doc.records is not None \
        else chunk_text(doc.text, settings.chunk_tokens)
    if not pieces:
        return {"source_id": source_id, "status": "empty", "chunks": 0}

    # the slow, failure-prone step (model API) happens before anything is written
    emb = get_embedder()
    vectors = emb.embed([p.text for p in pieces], kind="document", engagement_id=engagement_id)

    try:
        db.sources().insert_one({
            "_id": source_id, "source_key": doc.source_key, "version": version, "engagement_id": engagement_id,
            "title": doc.title, "kind": doc.kind, "owner": doc.owner, "doc_date": doc.doc_date, "mime": doc.mime,
            "uri": doc.uri, "tags": doc.tags, "content_hash": content_hash,
            "raw_text": doc.text if doc.records is None else None, "record_count": len(doc.records or []),
            "chunk_count": len(pieces), "privacy_findings": findings, "status": "pending", "ingested_at": now,
        })
    except DuplicateKeyError:  # another worker took this version number a moment ago
        return _in_progress(source_id)
    try:
        db.chunks().insert_many([{
            "_id": f"{source_id}#{i}", "source_id": source_id, "engagement_id": engagement_id, "kind": doc.kind,
            "owner": doc.owner, "doc_date": doc.doc_date, "title": doc.title, "section_path": p.section_path,
            "chunk_index": i, "char_start": p.char_start, "char_end": p.char_end, "text": p.text,
            "fields": p.fields, "embedding": v, "embedding_model": emb.name, "status": "pending",
            "ingested_at": now,
        } for i, (p, v) in enumerate(zip(pieces, vectors, strict=True))])
        _activate(engagement_id, doc.source_key, source_id, version)
    except Exception:
        _discard(source_id)  # best effort; if this process dies instead, _drop_pending cleans up later
        raise
    log.info("ingested %s (%d chunks)", source_id, len(pieces))
    return {"source_id": source_id, "status": "updated" if live else "created", "chunks": len(pieces),
            "privacy_findings": findings}


def ingest_path(path: str | Path, engagement_id: str, origin: str | None = None) -> list[dict]:
    """Ingest a local file/folder or a gs:// / s3:// object or folder. `origin` replaces the staging location as
    the recorded provenance (e.g. "upload://")."""
    if storage.is_remote(str(path)):
        tmp, uris = storage.fetch_to_temp(str(path))
        try:
            docs = load_folder(tmp)
            for d in docs:
                d.uri = uris.get(Path(d.uri).name, d.uri)  # provenance = original object
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    else:
        p = Path(path)
        docs = load_folder(p) if p.is_dir() else [load_file(p)]
    results = []
    for d in docs:
        if origin:
            d.uri = origin + re.split(r"[\\/]", d.uri)[-1]
        with span(f"ingest {d.source_key}"):
            results.append(ingest_document(d, engagement_id))
    return results
