"""Offline test setup: fake LLM, hash embeddings, in-memory MongoDB (mongomock) without search indexes.

Integration tests (tests/integration, marker `integration`) run against a real MongoDB with Atlas Search instead:
    VERITY_IT_MONGODB_URI="mongodb://localhost:27017/?directConnection=true" pytest -m integration
"""
import os
import tempfile
import time

INTEGRATION_URI = os.getenv("VERITY_IT_MONGODB_URI", "")
os.environ.update({"LLM_PROVIDER": "fake", "EMBEDDING_PROVIDER": "hash", "EMBEDDING_DIM": "256",
                   "VERITY_API_KEY": "", "VERITY_API_KEYS": "", "IAP_AUDIENCE": "", "CHECKPOINTER": "memory",
                   "MONGODB_URI": INTEGRATION_URI or "mongomock://", "RATE_LIMIT_PER_MINUTE": "0", "ENV": "test",
                   "SHARED_STATE": "memory", "QUEUE_BACKEND": "inline", "VERITY_ROLE": "all",
                   "STAGING_URI": tempfile.mkdtemp(prefix="verity-test-staging-"), "FAKE_LLM_LATENCY_MS": "0"})
if INTEGRATION_URI:
    os.environ.update({"MONGODB_DB": "verity_it", "ALLOW_SEARCH_FALLBACK": "0", "CHECKPOINTER": "mongodb"})

import mongomock  # noqa: E402
import pytest  # noqa: E402

from verity import db, shared_state  # noqa: E402
from verity.llm import gateway  # noqa: E402

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "data", "sample")
SAMPLE_OTHER = os.path.join(os.path.dirname(__file__), "..", "data", "sample-globex")


@pytest.fixture(autouse=True)
def fresh_process_state():
    """Rate limits, cooldowns and gateways live as long as the process; tests must not see each other's."""
    shared_state.reset()
    gateway._gateway.cache_clear()
    yield


@pytest.fixture()
def mdb(monkeypatch):
    d = mongomock.MongoClient(tz_aware=True)["verity_test"]
    monkeypatch.setattr(db, "_db", lambda: d)
    return d


@pytest.fixture()
def ingested(mdb):
    from verity.ingest.pipeline import ingest_path

    return mdb, ingest_path(SAMPLE, "acme-payments")


@pytest.fixture()
def two_tenants(ingested):
    from verity.ingest.pipeline import ingest_path

    ingest_path(SAMPLE_OTHER, "globex-logistics")
    return ingested[0]


def wait_for_job(client, links: dict, timeout_s: float = 20.0, headers: dict | None = None) -> dict:
    """Poll a job like an API client would, until it is finished."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        job = client.get(links["status_url"], headers=headers).json()
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job did not finish: {job}")
