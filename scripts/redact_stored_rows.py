"""Redact CSV/JSON rows that version 1 stored as they were. Run once after upgrading to version 2.

    python -m scripts.redact_stored_rows                          # dry run: what would change
    python -m scripts.redact_stored_rows --apply
    python -m scripts.redact_stored_rows --apply --engagement acme-payments

Importing the files again would only fix the newest version. This rewrites the rows of every stored version (fields,
text, embedding) and deletes what was derived from them in an affected engagement: runs, cached answers, finished jobs
and agent checkpoints quote passages. Counts and kinds of findings are printed, never the values.
"""
from __future__ import annotations

import argparse
import json

from verity import db
from verity.embeddings import get_embedder
from verity.ingest.chunker import chunk_records
from verity.ingest.loaders import Document
from verity.ingest.pipeline import _hash
from verity.observability.logs import configure_logging
from verity.repositories import get_repos, id_prefix
from verity.security import redact_records


def redact_source(source: dict, apply: bool) -> dict | None:
    """Redact one stored table. None when there is nothing to redact."""
    chunks = list(db.chunks().find({"source_id": source["_id"], "fields": {"$ne": None}}).sort("chunk_index", 1))
    rows, findings = redact_records([c["fields"] for c in chunks])
    changed = [i for i, (c, row) in enumerate(zip(chunks, rows, strict=True)) if c["fields"] != row]
    if not changed:
        return None
    if apply:
        pieces = chunk_records(rows, source["title"])
        vectors = get_embedder().embed([pieces[i].text for i in changed], engagement_id=source["engagement_id"])
        for i, vector in zip(changed, vectors, strict=True):
            db.chunks().update_one({"_id": chunks[i]["_id"]},
                                   {"$set": {"fields": rows[i], "text": pieces[i].text, "embedding": vector}})
        # the hash is taken after redaction, so importing the original file again is recognised as unchanged
        content_hash = _hash(Document(source["source_key"], source["title"], source["kind"], records=rows))
        db.sources().update_one({"_id": source["_id"]},
                                {"$set": {"privacy_findings": findings, "content_hash": content_hash}})
    return {"source": source["_id"], "status": source["status"], "rows": len(rows), "redacted_rows": len(changed),
            "findings": findings}


def delete_derived(engagement_id: str) -> dict[str, int]:
    scope = {"engagement_id": engagement_id}
    counts = {"runs": db.runs().delete_many(scope).deleted_count,
              "answer_cache": db.answer_cache().delete_many(scope).deleted_count,
              "jobs": db.jobs().delete_many({**scope, "status": {"$in": ["succeeded", "failed"]}}).deleted_count}
    for name in db.CHECKPOINT_COLLECTIONS:
        threads = {"thread_id": {"$regex": id_prefix(engagement_id).pattern}}
        counts[name] = db.checkpoints(name).delete_many(threads).deleted_count
    return counts


def run(apply: bool = False, engagement_id: str | None = None) -> dict:
    query: dict = {"record_count": {"$gt": 0}} | ({"engagement_id": engagement_id} if engagement_id else {})
    report: dict = {"applied": apply, "checked": 0, "sources": [], "deleted": {}}
    affected = set()
    for source in list(db.sources().find(query, {"raw_text": 0})):
        report["checked"] += 1
        result = redact_source(source, apply)
        if result:
            report["sources"].append(result)
            affected.add(source["engagement_id"])
    if apply:
        for engagement in sorted(affected):
            report["deleted"][engagement] = delete_derived(engagement)
            get_repos().engagements.bump(engagement)
            get_repos().audit.record("migration", "rows.redact", engagement)
    return report


def main() -> None:
    configure_logging()
    ap = argparse.ArgumentParser(description="Redact CSV/JSON rows stored by version 1")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: only report them)")
    ap.add_argument("--engagement")
    a = ap.parse_args()
    report = run(a.apply, a.engagement)
    print(json.dumps(report, indent=2))
    if report["sources"] and not a.apply:
        print("\nDry run, nothing was changed. Repeat with --apply.")


if __name__ == "__main__":
    main()
