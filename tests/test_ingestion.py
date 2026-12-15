"""Redaction of structured rows, and imports that are interrupted, overlap or fail half-way."""
import json

import pytest
from pymongo.errors import ServerSelectionTimeoutError

from verity import db
from verity.ingest import pipeline
from verity.ingest.loaders import Document
from verity.llm.errors import LLMError
from verity.repositories import now
from verity.retrieval.hybrid import Filters, hybrid_search
from verity.security import redact_records

ENG = "acme-payments"
ACME, GLOBEX = ENG, "globex-logistics"


def doc(text: str, key: str = "runbook") -> Document:
    return Document(source_key=key, title="Runbook", kind="runbook", text=f"# Failover\n\n{text}")


def test_record_redaction_is_field_aware():
    rows, found = redact_records([{"api_key": "abc", "token_count": 5, "card": 4111111111111111, "epoch": 1700000000,
                                   "notes": ["call x@y.io", "ok"], "paid": True, "secret": None}])
    assert rows == [{"api_key": "[REDACTED:secret]", "token_count": 5, "card": "[REDACTED:credit_card]",
                     "epoch": 1700000000, "notes": ["call [REDACTED:email]", "ok"], "paid": True, "secret": None}]
    assert found == ["credit_card", "email", "password"]


def test_rows_stored_by_version_1_are_redacted_in_place(mdb, tmp_path, monkeypatch):
    from scripts.redact_stored_rows import run
    from verity.ingest import pipeline

    table = tmp_path / "oncall.csv"
    with monkeypatch.context() as v1:
        v1.setattr(pipeline, "redact_records", lambda rows: (rows, []))
        for minutes in (12, 15):  # two versions: the superseded one has to be cleaned as well
            table.write_text(f"service,contact,since,minutes\npay-api,jane.doe@acme.com,2024-03-01,{minutes}\n"
                             "ledger,nobody,2024-03-02,3\n")
            pipeline.ingest_path(table, ACME)
        (tmp_path / "clean.csv").write_text("service,minutes\npay-api,1\n")
        pipeline.ingest_path(tmp_path / "clean.csv", ACME)
    for name in ("runs", "answer_cache"):
        mdb[name].insert_one({"engagement_id": ACME, "passage": "contact: jane.doe@acme.com"})
        mdb[name].insert_one({"engagement_id": GLOBEX, "passage": "unrelated"})
    mdb["checkpoints"].insert_one({"thread_id": f"{ACME}:r1", "state": "jane.doe@acme.com"})

    def leaks():
        return sum("jane.doe" in json.dumps(d, default=str) for name in mdb.list_collection_names()
                   for d in mdb[name].find({}, {"embedding": 0}))

    before = leaks()
    dry = run()
    assert {s["source"]: s["redacted_rows"] for s in dry["sources"]} == {f"{ACME}:oncall@v1": 1, f"{ACME}:oncall@v2": 1}
    assert "jane.doe" not in json.dumps(dry) and leaks() == before == 5

    run(apply=True)
    assert leaks() == 0 and mdb["runs"].count_documents({"engagement_id": GLOBEX}) == 1
    row = mdb["chunks"].find_one({"_id": f"{ACME}:oncall@v2#0"})
    assert row["fields"]["contact"] == "[REDACTED:email]" and row["fields"]["minutes"] == 15
    assert "contact: [REDACTED:email]" in row["text"] and "since: 2024-03-01" in row["text"]
    assert run(apply=True)["sources"] == []  # repeating it changes nothing
    assert pipeline.ingest_path(table, ACME)[0]["status"] == "unchanged"


def test_worker_killed_mid_ingest_keeps_the_old_version_live(mdb, monkeypatch):
    pipeline.ingest_document(doc("Fail over with the blue button."), ENG)

    class Killed(BaseException):
        """Like SIGKILL: no except or finally block of the application gets to clean up."""

    real = pipeline._activate

    def die(*a):
        raise Killed

    monkeypatch.setattr(pipeline, "_activate", die)
    with pytest.raises(Killed):
        pipeline.ingest_document(doc("Fail over with the red button."), ENG)

    hits = hybrid_search("failover button", Filters(ENG), k=5)
    assert [h.text for h in hits] == ["Failover\n\nFail over with the blue button."]
    assert db.sources().count_documents({"status": "pending"}) == 1

    # right after the crash nobody can tell a dead worker from a busy one, so a redelivered job has to wait ...
    monkeypatch.setattr(pipeline, "_activate", real)
    assert pipeline.ingest_document(doc("Fail over with the red button."), ENG)["status"] == "in_progress"
    # ... and takes over once the leftovers are older than any live worker's could be
    db.sources().update_many({"status": "pending"}, {"$set": {"ingested_at": now() - 2 * pipeline.STALE_PENDING}})
    res = pipeline.ingest_document(doc("Fail over with the red button."), ENG)
    assert res["status"] == "updated" and res["source_id"].endswith("@v2")
    hits = hybrid_search("failover button", Filters(ENG), k=5)
    assert [h.text for h in hits] == ["Failover\n\nFail over with the red button."]
    assert db.sources().count_documents({"status": "pending"}) == 0
    assert db.chunks().count_documents({"status": "pending"}) == 0


def test_slow_older_import_does_not_replace_a_newer_one(mdb, monkeypatch):
    """Version 1 is imported by a slow worker; version 2 arrives and goes live before it is done."""
    real = pipeline._activate

    def overtaken(*args):
        monkeypatch.setattr(pipeline, "_activate", real)
        assert pipeline.ingest_document(doc("newer text"), ENG)["source_id"].endswith("@v2")
        return real(*args)

    monkeypatch.setattr(pipeline, "_activate", overtaken)
    pipeline.ingest_document(doc("older text"), ENG)
    states = {s["version"]: s["status"] for s in db.sources().find()}
    assert states == {1: "superseded", 2: "active"}
    assert [h.text for h in hybrid_search("text", Filters(ENG))] == ["Failover\n\nnewer text"]


def test_failed_embedding_writes_nothing(mdb, monkeypatch):
    class Broken:
        name = "broken"

        def embed(self, *a, **k):
            raise LLMError("embedding quota")

    monkeypatch.setattr(pipeline, "get_embedder", Broken)
    with pytest.raises(LLMError):
        pipeline.ingest_document(doc("text"), ENG)
    assert db.sources().count_documents({}) == 0 and db.chunks().count_documents({}) == 0


def test_failed_insert_leaves_no_partial_version(mdb, monkeypatch):
    def broken(*a):
        raise ServerSelectionTimeoutError("primary stepped down")

    monkeypatch.setattr(pipeline, "_activate", broken)
    with pytest.raises(ServerSelectionTimeoutError):
        pipeline.ingest_document(doc("text"), ENG)
    assert db.sources().count_documents({}) == 0 and db.chunks().count_documents({}) == 0
