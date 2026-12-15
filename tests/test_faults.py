"""Fault injection: what the system does when its parts fail. Every test breaks something on purpose and checks
that the damage stays contained - no lost data, no duplicate work, no endless spending, no leaked internals."""
import base64
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

from tests.conftest import wait_for_job
from verity import db, jobs, service
from verity.api import main, routes
from verity.config import settings
from verity.ingest import pipeline
from verity.ingest.loaders import Document
from verity.llm.errors import LLMError, QuotaExhausted
from verity.repositories import get_repos, now
from verity.retrieval.hybrid import Filters, SearchUnavailable, hybrid_search

ENG = "acme-payments"
ASK = {"engagement_id": ENG, "question": "What caused the ERR-4471 errors on PAY-API?"}


class RecordingQueue(jobs.JobQueue):
    """Holds messages until the test delivers them - as often as it likes."""

    def __init__(self):
        self.messages = []

    def publish(self, job_id):
        self.messages.append(job_id)


@pytest.fixture()
def queue():
    q = RecordingQueue()
    main.app.dependency_overrides[jobs.get_queue] = lambda: q
    yield q
    main.app.dependency_overrides.clear()


@pytest.fixture()
def client(ingested):
    with TestClient(main.app, raise_server_exceptions=False) as c:
        yield c


def push(job_id: str) -> dict:
    return {"message": {"data": base64.b64encode(json.dumps({"job_id": job_id}).encode()).decode(), "messageId": "1"},
            "subscription": "projects/p/subscriptions/s"}


# ----------------------------------------------------------------------------- jobs: at-least-once delivery

def test_duplicate_delivery_runs_a_job_once(client, queue, monkeypatch):
    runs = []
    real = service.ask
    monkeypatch.setattr(service, "ask", lambda *a, **k: runs.append(1) or real(*a, **k))
    links = client.post("/jobs/ask", json=ASK).json()
    assert links["status"] == "queued" and queue.messages == [links["job_id"]]
    for _ in range(3):
        assert client.post("/tasks/jobs", json=push(links["job_id"])).status_code == 204
    job = client.get(links["status_url"]).json()
    assert job["status"] == "succeeded" and job["result"]["status"] == "answered" and len(runs) == 1


def test_repeated_request_with_idempotency_key_creates_one_job(client, queue):
    head = {"Idempotency-Key": "click-1"}
    first, second = (client.post("/jobs/ask", json=ASK, headers=head).json() for _ in range(2))
    assert first["job_id"] == second["job_id"] and len(queue.messages) == 1
    assert client.post("/jobs/ask", json=ASK).json()["job_id"] != first["job_id"]


def test_job_stored_but_never_published_is_repaired_by_the_next_request(client, queue):
    head = {"Idempotency-Key": "click-2"}
    job_id = client.post("/jobs/ask", json=ASK, headers=head).json()["job_id"]
    queue.messages.clear()  # the process died between the insert and the publish
    db.jobs().update_one({"_id": job_id}, {"$set": {"updated_at": now() - timedelta(minutes=5)}})
    client.post("/jobs/ask", json=ASK, headers=head)
    assert queue.messages == [job_id]


def test_dead_workers_job_is_taken_over_after_the_lease(client, queue):
    job_id = client.post("/jobs/ask", json=ASK).json()["job_id"]
    get_repos().jobs.claim(job_id, "dead-worker", lease_until=now() + timedelta(minutes=5))
    # still leased: ask for redelivery, because acknowledging would lose the job if that worker is dead
    assert client.post("/tasks/jobs", json=push(job_id)).status_code == 503
    db.jobs().update_one({"_id": job_id}, {"$set": {"lease_until": now() - timedelta(seconds=1)}})
    assert client.post("/tasks/jobs", json=push(job_id)).status_code == 204
    job = db.jobs().find_one({"_id": job_id})
    assert job["status"] == "succeeded" and job["attempts"] == 2
    # the "dead" worker was only slow: its late result must not replace the good one
    assert not get_repos().jobs.finish(job_id, "dead-worker", "failed", error="late")
    assert db.jobs().find_one({"_id": job_id})["status"] == "succeeded"


def test_transient_failures_are_retried_then_reported(client, queue, monkeypatch):
    def down(*a, **k):
        raise LLMError("all models unavailable")

    monkeypatch.setattr(service, "ask", down)
    job_id = client.post("/jobs/ask", json=ASK).json()["job_id"]
    codes = [client.post("/tasks/jobs", json=push(job_id)).status_code for _ in range(settings.job_max_attempts)]
    assert codes == [503] * (settings.job_max_attempts - 1) + [204]
    job = db.jobs().find_one({"_id": job_id})
    assert job["status"] == "failed" and "all models unavailable" in job["error"]


def test_job_is_not_retried_when_the_daily_quota_is_gone(client, queue, monkeypatch):
    def empty(*a, **k):
        raise QuotaExhausted("quota used up")

    monkeypatch.setattr(service, "ask", empty)
    job_id = client.post("/jobs/ask", json=ASK).json()["job_id"]
    assert client.post("/tasks/jobs", json=push(job_id)).status_code == 204
    job = db.jobs().find_one({"_id": job_id})
    assert job["status"] == "failed" and job["attempts"] == 1 and "quota" in job["error"]


def test_job_that_kills_its_worker_is_given_up(client, queue):
    job_id = client.post("/jobs/ask", json=ASK).json()["job_id"]
    db.jobs().update_one({"_id": job_id}, {"$set": {"status": "running", "attempts": settings.job_max_attempts,
                                                    "lease_until": now() - timedelta(seconds=1)}})
    assert client.post("/tasks/jobs", json=push(job_id)).status_code == 204
    assert "gave up" in db.jobs().find_one({"_id": job_id})["error"]


def test_bugs_fail_the_job_without_leaking_details(client, queue, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("secret host db-7.internal")

    monkeypatch.setattr(service, "ask", boom)
    job_id = client.post("/jobs/ask", json=ASK).json()["job_id"]
    assert client.post("/tasks/jobs", json=push(job_id)).status_code == 204  # a retry would fail the same way
    assert db.jobs().find_one({"_id": job_id})["error"] == "internal error"


def test_malformed_messages_are_dropped(client):
    for body in ({}, {"message": {}}, {"message": {"data": "%%%"}}, push("no-such-job")):
        assert client.post("/tasks/jobs", json=body).status_code == 204


def test_progress_stream_ends_with_the_result_and_resumes(client):
    links = client.post("/jobs/ask", json=ASK).json()
    wait_for_job(client, links)
    text = client.get(links["events_url"]).text
    steps = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ") and '"step"' in line]
    assert [s["step"] for s in steps if s["type"] == "end"][:3] == ["recall_memory", "supervisor", "researcher"]
    assert text.rstrip().endswith('data: {"status": "succeeded", "error": null}')
    last = steps[-2]["seq"]
    resumed = client.get(links["events_url"], headers={"Last-Event-ID": str(last)}).text
    assert resumed.count("event: step") == 1


def test_pubsub_publish_request(monkeypatch):
    sent = {}

    class Session:
        def post(self, url, json, timeout):
            sent.update(url=url, body=json)
            return self

        def raise_for_status(self): ...

    q = jobs.PubSubQueue("projects/p/topics/verity-jobs")
    monkeypatch.setattr(jobs.PubSubQueue, "_session", lambda self: Session())
    q.publish("job-1")
    assert sent["url"] == "https://pubsub.googleapis.com/v1/projects/p/topics/verity-jobs:publish"
    assert jobs.decode_push({"message": sent["body"]["messages"][0]}) == "job-1"


# ----------------------------------------------------------------------------- ingestion


def test_import_waits_for_another_workers_import_of_the_same_file(client, queue):
    md = b"---\ntitle: Shared\n---\n# Shared\n\nsame content\n"
    files = [("files", ("shared.md", md, "text/markdown"))]
    job_id = client.post("/ingest", data={"engagement_id": ENG}, files=files).json()["job_id"]
    same = pipeline._hash(Document(source_key="shared", title="", kind="", text="# Shared\n\nsame content\n"))
    db.sources().insert_one({"_id": f"{ENG}:shared@v1", "engagement_id": ENG, "source_key": "shared", "version": 1,
                             "status": "pending", "content_hash": same, "ingested_at": now(), "chunk_count": 1})
    assert client.post("/tasks/jobs", json=push(job_id)).status_code == 503  # redeliver later
    db.sources().update_one({"_id": f"{ENG}:shared@v1"}, {"$set": {"status": "active"}})  # the other one finished
    assert client.post("/tasks/jobs", json=push(job_id)).status_code == 204
    assert db.jobs().find_one({"_id": job_id})["result"]["results"][0]["status"] == "unchanged"


def test_unreadable_upload_fails_the_job_with_a_reason(client):
    r = client.post("/ingest", data={"engagement_id": ENG}, files=[("files", ("broken.json", b"{oops", "text/json"))])
    job = wait_for_job(client, r.json())
    assert job["status"] == "failed" and "Expecting" in job["error"]


def test_oversized_upload_is_rejected_while_reading(client, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    r = client.post("/ingest", data={"engagement_id": ENG},
                    files=[("files", ("big.md", b"x" * (1024 * 1024 + 1), "text/markdown"))])
    assert r.status_code == 413 and db.jobs().count_documents({}) == 0


# ----------------------------------------------------------------------------- models


def test_slow_model_returns_504_and_stops_spending(client, monkeypatch):
    monkeypatch.setattr(settings, "request_deadline_s", 0.3)
    monkeypatch.setattr(settings, "fake_llm_latency_ms", 120)
    r = client.post("/ask", json={**ASK, "use_cache": False})
    assert r.status_code == 504 and "/jobs/ask" in r.json()["detail"]
    run = db.runs().find_one({"status": "error"})  # the spent tokens stay visible in the metrics
    assert "DeadlineExceeded" in run["error"] and 1 <= run["totals"]["llm_calls"] <= 4


# ----------------------------------------------------------------------------- database and search

def test_database_down_is_503_without_internals(client, monkeypatch):
    def down(*a, **k):
        raise ServerSelectionTimeoutError("cluster0-shard-00-00.abcde.mongodb.net:27017: timed out")

    monkeypatch.setattr(routes, "hybrid_search", down)
    r = client.post("/search", json={"engagement_id": ENG, "query": "ERR-4471"})
    assert r.status_code == 503 and r.headers["Retry-After"] and "mongodb.net" not in r.text
    monkeypatch.setattr(db, "ping", down)
    assert client.get("/readyz").status_code == 503
    assert client.get("/healthz").status_code == 200  # restarting the instance would not bring the database back


def test_search_outage_is_not_hidden_in_production(client, monkeypatch):
    monkeypatch.setattr(settings, "allow_search_fallback", False)
    with pytest.raises(SearchUnavailable):
        hybrid_search("ERR-4471", Filters(ENG))
    assert client.post("/search", json={"engagement_id": ENG, "query": "ERR-4471"}).status_code == 503
    monkeypatch.setattr(db, "missing_search_indexes", lambda: ["chunks.chunks_vector"])
    r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["missing_search_indexes"] == ["chunks.chunks_vector"]


def test_answer_cache_outage_costs_money_not_answers(client, monkeypatch):
    class NoVectorIndex:
        def aggregate(self, *_a, **_k):
            raise OperationFailure("index not found")

        def insert_one(self, _doc): ...

    monkeypatch.setattr(db, "answer_cache", NoVectorIndex)
    monkeypatch.setattr(settings, "allow_search_fallback", True)
    looked_up = service._cache_lookup
    monkeypatch.setattr(service, "_cache_lookup", lambda *a: _without_fallback(monkeypatch, looked_up, a))
    r = client.post("/ask", json=ASK)
    assert r.status_code == 200 and r.json()["cache"] == {"hit": False}


def _without_fallback(monkeypatch, fn, args):
    with monkeypatch.context() as m:
        m.setattr(settings, "allow_search_fallback", False)
        return fn(*args)
