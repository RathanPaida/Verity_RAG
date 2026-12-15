"""API-level tests (FastAPI TestClient) on the offline stack."""
import pytest
from fastapi.testclient import TestClient

from tests.conftest import wait_for_job
from verity import jobs
from verity.api import main


@pytest.fixture()
def client(ingested):
    with TestClient(main.app) as c:
        yield c


def test_ui_and_health(client):
    assert "Verity" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200
    h = client.get("/health").json()
    assert h["llm"] == "fake" and h["mongo"] == "mongomock"


def test_sources_chunks_and_search(client):
    srcs = client.get("/sources", params={"engagement_id": "acme-payments"}).json()
    assert {s["source_key"] for s in srcs} >= {"arch-overview", "incidents"}
    src = client.get("/sources/acme-payments:arch-overview@v1").json()
    assert "multi-region active-active" in src["raw_text"]
    hits = client.post("/search", json={"engagement_id": "acme-payments", "query": "ERR-4471", "mode": "text"}).json()
    assert hits[0]["source_id"].startswith("acme-payments:postmortem-2024-03-pay-api")
    chunk = client.get(f"/chunks/{hits[0]['chunk_id']}").json()
    assert src["raw_text"] or chunk["text"]


def test_upload_creates_new_version(client, tmp_path):
    md = "---\ntitle: Repo\nkind: repo\n---\n# Repo\n\nCoverage is now 70% after the Q4 push.\n"
    r = client.post("/ingest", data={"engagement_id": "acme-payments"},
                    files=[("files", ("repo-summary.md", md.encode(), "text/markdown"))])
    assert r.status_code == 202
    res = wait_for_job(client, r.json())["result"]["results"][0]
    assert res["source_id"] == "acme-payments:repo-summary@v2" and res["status"] == "updated"
    new = client.get("/sources/acme-payments:repo-summary@v2").json()
    assert new["status"] == "active" and new["uri"] == "upload://repo-summary.md"  # not the staging path
    old = client.get("/sources/acme-payments:repo-summary@v1").json()
    assert old["status"] == "superseded"
    bad = client.post("/ingest", data={"engagement_id": "acme-payments"},
                      files=[("files", ("x.exe", b"MZ", "application/octet-stream"))])
    assert bad.status_code == 415


def test_ask_cache_metrics_and_run(client):
    body = {"engagement_id": "acme-payments", "question": "What caused the ERR-4471 errors on PAY-API?"}
    first = client.post("/ask", json=body).json()
    assert first["status"] == "answered" and not first["cache"]["hit"]
    second = client.post("/ask", json=body).json()
    assert second["cache"]["hit"] and second["metrics"]["cost_usd"] == 0
    # memory changes the corpus fingerprint -> cache invalidated
    client.post("/feedback", json={"engagement_id": "acme-payments", "type": "preference",
                                   "content": "Keep briefs to three findings"})
    third = client.post("/ask", json=body).json()
    assert not third["cache"]["hit"]
    m = client.get("/metrics", params={"engagement_id": "acme-payments"}).json()
    assert m["runs"] == 2 and m["latency_ms"]["p95"] is not None
    assert {"supervisor", "researcher", "verifier"} <= {n["_id"] for n in m["nodes"]}
    run = client.get(f"/runs/{first['run_id']}", params={"engagement_id": "acme-payments"}).json()
    assert run["citations"] and run["totals"]["tool_calls"] >= 1


def test_eval_endpoint(client):
    r = client.post("/eval", json={"engagement_id": "acme-payments", "modes": ["text", "hybrid"], "k": 5,
                                   "agent": True, "judge": True}).json()
    assert r["summary"]["hybrid.recall"] >= 0.8
    assert r["agent"]["abstention_accuracy"] >= 0.75
    assert client.get("/eval/history", params={"engagement_id": "acme-payments"}).json()


def test_gcs_event_routing(client, monkeypatch):
    seen = []
    monkeypatch.setattr(jobs, "ingest_path", lambda p, e, origin=None: seen.append((p, e)) or [])
    head = {"ce-type": "google.cloud.storage.object.v1.finalized", "ce-id": "event-1"}
    event = {"bucket": "verity-raw", "name": "acme-payments/new-postmortem.md"}
    first = client.post("/events/gcs", headers=head, json=event)
    again = client.post("/events/gcs", headers=head, json=event)  # Eventarc delivers at least once
    assert first.status_code == 200 and again.json() == first.json()
    wait_for_job(client, {"status_url": f"/jobs/{first.json()['job_id']}?engagement_id=acme-payments"})
    assert seen == [("gs://verity-raw/acme-payments/new-postmortem.md", "acme-payments")]
    for name in ("no-folder.md", "_staging/x.md", "acme-payments/binary.exe"):
        assert "skipped" in client.post("/events/gcs", headers=head, json={**event, "name": name}).json()
    assert client.post("/events/gcs", json={}).status_code == 400


def test_api_key_enforced(client, monkeypatch):
    monkeypatch.setattr(main.settings, "api_key", "s3cret")
    assert client.get("/engagements").status_code == 401
    assert client.get("/engagements", headers={"X-API-Key": "s3cret"}).status_code == 200


def test_eval_gate_detects_regression():
    from eval.run_eval import gate
    assert gate({"hybrid.recall": 0.80}, {"hybrid.recall": 0.90})
    assert not gate({"hybrid.recall": 0.89}, {"hybrid.recall": 0.90})
