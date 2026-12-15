"""The production data path on a real MongoDB with Atlas Search: $vectorSearch, $search, transactions, TTL and
partial indexes, the LangGraph checkpointer. The rest of the suite uses an in-memory fake that has none of these.

    docker run -d -p 27017:27017 --name atlas mongodb/mongodb-atlas-local:8.0
    VERITY_IT_MONGODB_URI="mongodb://localhost:27017/?directConnection=true" pytest -m integration

Local search fallbacks are disabled (ALLOW_SEARCH_FALLBACK=0), so a test cannot pass without Atlas Search.
"""
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from eval.metrics import source_key
from tests.conftest import INTEGRATION_URI, SAMPLE, SAMPLE_OTHER, wait_for_job

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not INTEGRATION_URI, reason="VERITY_IT_MONGODB_URI is not set")]

ENG, OTHER = "acme-payments", "globex-logistics"


def eventually(check, timeout_s: float = 60.0):
    """Atlas Search is eventually consistent: new documents become searchable after about a second."""
    end = time.monotonic() + timeout_s
    while True:
        value = check()
        if value or time.monotonic() > end:
            return value
        time.sleep(0.5)


@pytest.fixture(scope="module")
def atlas():
    from verity import db
    from verity.config import settings
    from verity.ingest.pipeline import ingest_path
    from verity.retrieval.hybrid import Filters, hybrid_search

    db.client().drop_database(settings.mongodb_db)
    assert db.missing_search_indexes(max_age_s=0) == ["chunks.chunks_vector", "chunks.chunks_text"]
    db.ensure_indexes(settings.embedding_dim, wait=True)
    assert db.missing_search_indexes(max_age_s=0) == []
    results = ingest_path(SAMPLE, ENG) + ingest_path(SAMPLE_OTHER, OTHER)
    assert all(r["status"] == "created" for r in results)
    active = db.chunks().count_documents({"engagement_id": ENG, "status": "active"})
    assert eventually(lambda: len(hybrid_search("payments", Filters(ENG), k=50, mode="vector")) >= min(50, active))
    assert eventually(lambda: hybrid_search("ERR-4471", Filters(ENG), mode="text"))
    yield db
    db.client().drop_database(settings.mongodb_db)


def test_both_legs_run_on_atlas_and_agree_with_the_local_indexes(atlas):
    from verity.retrieval.hybrid import Filters, backends, get_retriever, hybrid_search

    f = Filters(ENG)
    hits = hybrid_search("ERR-4471", f, k=3)
    assert backends() == {"vector": "atlas", "text": "atlas"}
    assert source_key(hits[0].source_id) == "postmortem-2024-03-pay-api" and hits[0].text_rank
    from verity.embeddings import embed_query

    query = "database failover across regions"
    local = get_retriever().corpus(ENG).search_vector(embed_query(query), f, 5)
    remote = get_retriever().vector(query, f, 5)
    assert [d["_id"] for d, _ in remote] == [d["_id"] for d, _ in local]
    assert [s for _, s in remote] == pytest.approx([s for _, s in local], abs=1e-4)


def test_metadata_filters_and_tenant_isolation(atlas):
    from datetime import datetime, timezone

    from verity.retrieval.hybrid import Filters, hybrid_search

    for mode in ("vector", "text", "hybrid"):
        hits = hybrid_search("SOC 2 Type II audit result no exceptions", Filters(ENG), k=20, mode=mode)
        assert hits and all(h.source_id.startswith(f"{ENG}:") for h in hits)
        only = hybrid_search("failover", Filters(ENG, kinds=["runbook"]), k=10, mode=mode)
        assert only and {h.kind for h in only} == {"runbook"}
        since = datetime(2024, 6, 1, tzinfo=timezone.utc)
        recent = hybrid_search("outage region failover", Filters(ENG, date_from=since), k=10, mode=mode)
        assert recent and all(h.doc_date >= since for h in recent)


def test_new_version_is_swapped_in_one_transaction(atlas):
    from verity import db
    from verity.ingest import pipeline
    from verity.ingest.loaders import Document
    from verity.retrieval.hybrid import Filters, hybrid_search

    def version(word):
        return Document(source_key="swap", title="Swap", kind="repo", text=f"# Swap\n\nthe {word} release")

    pipeline.ingest_document(version("xylophone"), ENG)
    assert eventually(lambda: hybrid_search("xylophone", Filters(ENG), mode="text"))

    real = db.engagements
    db.engagements = lambda: (_ for _ in ()).throw(RuntimeError("crash inside the transaction"))
    try:
        with pytest.raises(RuntimeError):
            pipeline.ingest_document(version("marimba"), ENG)
    finally:
        db.engagements = real
    states = {d["_id"]: d["status"] for d in db.sources().find({"source_key": "swap"})}
    assert states == {f"{ENG}:swap@v1": "active"}  # rolled back completely

    pipeline.ingest_document(version("marimba"), ENG)
    assert eventually(lambda: hybrid_search("marimba", Filters(ENG), mode="text"))
    assert eventually(lambda: not hybrid_search("xylophone", Filters(ENG), mode="text"))
    states = {d["_id"]: d["status"] for d in db.sources().find({"source_key": "swap"})}
    assert sorted(states.values()) == ["active", "superseded"]


def test_concurrent_ingestion_of_one_file_creates_one_version(atlas):
    from verity import db
    from verity.ingest import pipeline
    from verity.ingest.loaders import Document

    def ingest(_):
        return pipeline.ingest_document(
            Document(source_key="race", title="Race", kind="repo", text="# Race\n\nsame content"), ENG)["status"]

    with ThreadPoolExecutor(8) as pool:
        statuses = list(pool.map(ingest, range(8)))
    assert statuses.count("created") == 1 and set(statuses) <= {"created", "unchanged", "in_progress"}
    assert db.sources().count_documents({"source_key": "race"}) == 1


def test_concurrent_versions_leave_exactly_the_newest_live(atlas):
    from verity import db
    from verity.ingest import pipeline
    from verity.ingest.loaders import Document

    def ingest(i):
        while True:  # "in_progress" = lost the race for a version number; jobs are redelivered in that case
            r = pipeline.ingest_document(
                Document(source_key="edits", title="Edits", kind="repo", text=f"# Edits\n\nedit number {i}"), ENG)
            if r["status"] != "in_progress":
                return r
            time.sleep(0.05)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(ingest, range(8)))
    versions = {s["version"]: s["status"] for s in db.sources().find({"source_key": "edits"})}
    assert len({r["source_id"] for r in results}) == 8 and sorted(versions) == list(range(1, 9))
    assert [v for v, status in versions.items() if status == "active"] == [8]
    live = db.chunks().distinct("source_id", {"source_id": {"$regex": f"^{ENG}:edits@"}, "status": "active"})
    assert live == [f"{ENG}:edits@v8"]


def test_shared_rate_limit_is_exact_under_concurrency(atlas):
    from verity.shared_state import MongoState

    with ThreadPoolExecutor(16) as pool:
        waits = list(pool.map(lambda _: MongoState().take("burst", 10, now=6_000_000_005.0), range(40)))
    assert waits.count(0.0) == 10


def test_api_jobs_checkpoints_cache_and_purge(atlas):
    from verity import db
    from verity.api import main

    with TestClient(main.app) as client:
        assert client.get("/readyz").json()["ready"] is True
        body = {"engagement_id": ENG, "question": "What caused the ERR-4471 errors on PAY-API?"}
        head = {"Idempotency-Key": "it-1"}
        with ThreadPoolExecutor(5) as pool:  # five clicks at once: the unique partial index lets one through
            links = list(pool.map(lambda _: client.post("/jobs/ask", json=body, headers=head).json(), range(5)))
        assert len({x["job_id"] for x in links}) == 1
        job = wait_for_job(client, links[0], timeout_s=60)
        assert job["status"] == "succeeded" and job["attempts"] == 1 and job["result"]["status"] == "answered"
        thread = f"{ENG}:{job['result']['run_id']}"
        assert db.checkpoints("checkpoints").count_documents({"thread_id": thread}) > 0

        def cached():
            r = client.post("/ask", json=body).json()
            return r if r["cache"]["hit"] else None

        hit = eventually(cached)  # found by $vectorSearch with the fingerprint as pre-filter
        assert hit and hit["cache"]["similarity"] == pytest.approx(1.0, abs=1e-3)
        client.post("/feedback", json={"engagement_id": ENG, "type": "preference", "content": "Three findings only"})
        assert not client.post("/ask", json=body).json()["cache"]["hit"]

        purge = client.delete(f"/engagements/{ENG}", params={"confirm": ENG}).json()
        assert wait_for_job(client, purge, timeout_s=60)["status"] == "succeeded"
        for name in (*db.COLLECTIONS, *db.CHECKPOINT_COLLECTIONS):
            left = db._db()[name].count_documents({"$or": [{"engagement_id": ENG}, {"engagements": ENG},
                                                           {"thread_id": {"$regex": f"^{ENG}:"}}]})
            assert left == (1 if name == "jobs" else left if name == "audit" else 0), name
        assert db.chunks().count_documents({"engagement_id": OTHER}) > 0


def test_embedding_cache_round_trip(atlas):
    from verity import db
    from verity.embeddings import CachedEmbedder, HashEmbedder, MongoVectorStore

    inner = HashEmbedder(64)
    a, b = (CachedEmbedder(inner, MongoVectorStore()) for _ in range(2))  # two instances
    first = a.embed(["alpha", "beta"], engagement_id="one")
    second = b.embed(["alpha"], engagement_id="two")
    assert b.hits == 1 and second[0] == pytest.approx(first[0], abs=1e-6)
    doc = db.embedding_cache().find_one({"_id": a._key("alpha", "document")})
    assert sorted(doc["engagements"]) == ["one", "two"] and len(doc["v"]) == 64 * 4


def test_setup_is_repeatable(atlas):
    from verity.config import settings

    atlas.ensure_indexes(settings.embedding_dim, wait=True)
    assert os.getenv("ALLOW_SEARCH_FALLBACK") == "0" and atlas.missing_search_indexes(max_age_s=0) == []
