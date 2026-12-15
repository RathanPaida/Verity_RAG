"""The local search path: indexes per corpus version, filters that match the database's."""
from verity import db
from verity.retrieval.hybrid import Filters, get_retriever, hybrid_search


def test_local_indexes_follow_corpus_changes(ingested):
    from verity.ingest import pipeline
    from verity.ingest.loaders import Document

    f = Filters("acme-payments")
    before = get_retriever().corpus("acme-payments")
    assert get_retriever().corpus("acme-payments") is before  # reused between queries
    pipeline.ingest_document(Document(source_key="zebra", title="Zebra", kind="repo", text="# Z\n\nzebrafish"),
                             "acme-payments")
    assert hybrid_search("zebrafish", f, k=1)[0].source_id == "acme-payments:zebra@v1"
    assert get_retriever().corpus("acme-payments") is not before


def test_local_filters_match_database_filters(ingested):
    from datetime import datetime, timezone

    cases = [Filters("acme-payments", kinds=["postmortem", "slo"]),
             Filters("acme-payments", owners=["acme-platform-team"]),
             Filters("acme-payments", date_from=datetime(2024, 5, 1),
                     date_to=datetime(2024, 12, 31, tzinfo=timezone.utc)),
             Filters("acme-payments", source_ids=["acme-payments:arch-overview@v1"])]
    docs = list(db.chunks().find({"engagement_id": "acme-payments", "status": "active"}))
    for f in cases:
        assert {d["_id"] for d in docs if f.allows(d)} == {d["_id"] for d in db.chunks().find(f.mql())} != set()
