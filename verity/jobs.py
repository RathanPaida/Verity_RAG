"""Background jobs: agent runs, ingestion and purges outside the HTTP request that started them.

    API: submit() -> job document (queued) -> JobQueue.publish(job id)
    worker: run_job(job id) -> claim (lease) -> handler -> result on the job document

The queue may deliver a message twice or to two workers at once; the claim in JobRepository makes the job run
once anyway. If a worker dies, its lease expires, the queue redelivers and another worker takes over. Transient
failures (model provider, database, search) go back to the queue until JOB_MAX_ATTEMPTS; everything else fails
the job with a message. Progress goes into the job document, so any API instance can stream it (`/jobs/{id}/events`).
"""
from __future__ import annotations

import base64
import itertools
import json
import logging
import os
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import lru_cache
from typing import Any

from pymongo.errors import PyMongoError

from . import service, storage
from .config import settings
from .deadline import DeadlineExceeded, deadline
from .ingest.pipeline import ingest_path
from .llm.errors import LLMError, QuotaExhausted
from .observability.logs import request_id_var
from .observability.tracing import Span, report_progress
from .purge import purge_engagement
from .repositories import TERMINAL, Repositories, get_repos, now
from .retrieval.hybrid import SearchUnavailable

log = logging.getLogger("verity.jobs")

class TryLater(Exception):
    """Another worker holds something this job needs."""


# Worth another attempt: the cause is outside the job and usually gone in a minute
TRANSIENT = (LLMError, SearchUnavailable, PyMongoError, TryLater)
REPUBLISH_AFTER = timedelta(seconds=60)

# Outcomes of a delivery. DONE / FAILED / SKIPPED acknowledge the message, RETRY / BUSY ask for redelivery.
DONE, FAILED, SKIPPED, RETRY, BUSY = "done", "failed", "skipped", "retry", "busy"


# ----------------------------------------------------------------------------- queues

class JobQueue(ABC):
    @abstractmethod
    def publish(self, job_id: str) -> None: ...


class InlineQueue(JobQueue):
    """Development: a small thread pool in this process. Queued work is lost when the process stops."""

    def __init__(self, workers: int = 2, retry_delay_s: float = 2.0):
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="job")
        self._retry_delay_s = retry_delay_s

    def publish(self, job_id: str) -> None:
        self._pool.submit(self._run, job_id)

    def _run(self, job_id: str) -> None:
        try:
            while run_job(job_id) == RETRY:
                time.sleep(self._retry_delay_s)
        except Exception:
            log.exception("job %s crashed", job_id)


class PubSubQueue(JobQueue):
    """Production: a Pub/Sub topic whose push subscription calls the worker service (`POST /tasks/jobs`).
    Pub/Sub provides redelivery with backoff and a dead-letter topic. The REST call needs no extra SDK.
    PUBSUB_EMULATOR_HOST points it at Google's emulator, as in the official client libraries."""

    def __init__(self, topic: str):
        emulator = os.getenv("PUBSUB_EMULATOR_HOST")
        self._emulated = bool(emulator)
        self._url = f"{f'http://{emulator}' if emulator else 'https://pubsub.googleapis.com'}/v1/{topic}:publish"

    @lru_cache(maxsize=1)  # noqa: B019 - one queue per process
    def _session(self) -> Any:
        import google.auth
        import requests
        from google.auth.transport.requests import AuthorizedSession

        if self._emulated:
            return requests.Session()
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/pubsub"])
        return AuthorizedSession(credentials)

    def publish(self, job_id: str) -> None:
        data = base64.b64encode(json.dumps({"job_id": job_id}).encode()).decode()
        self._session().post(self._url, json={"messages": [{"data": data}]}, timeout=10).raise_for_status()


@lru_cache(maxsize=2)
def _queue(backend: str, topic: str) -> JobQueue:
    return PubSubQueue(topic) if backend == "pubsub" else InlineQueue()


def get_queue() -> JobQueue:
    """FastAPI dependency; override in tests."""
    return _queue(settings.queue_backend, settings.pubsub_topic)


# ----------------------------------------------------------------------------- submitting

def new_job_id() -> str:
    return uuid.uuid4().hex[:20]


def submit(kind: str, engagement_id: str, user_id: str, params: dict, queue: JobQueue, repos: Repositories,
           idempotency_key: str | None = None, job_id: str | None = None) -> tuple[dict, bool]:
    """Create and enqueue a job. (job, created): with an idempotency key, repeating the request (double click,
    client retry after a timeout) returns the first job instead of paying for a second run."""
    if kind not in HANDLERS:
        raise ValueError(f"unknown job kind {kind!r}")
    job: dict = {"_id": job_id or new_job_id(), "kind": kind, "engagement_id": engagement_id, "user_id": user_id,
                 "params": params, "status": "queued", "attempts": 0, "events": [], "result": None, "error": None,
                 "request_id": request_id_var.get(), "created_at": now(), "updated_at": now()}
    if idempotency_key:
        job["idempotency_key"] = f"{user_id}|{engagement_id}|{kind}|{idempotency_key}"
    job, created = repos.jobs.create(job)
    # a job can be stored but not published if the process died in between: a repeated request repairs that
    if created or (job["status"] == "queued" and now() - job["updated_at"] > REPUBLISH_AFTER):
        queue.publish(job["_id"])
    return job, created


# ----------------------------------------------------------------------------- running

def _run_ask(job: dict, repos: Repositories) -> dict:
    p = job["params"]
    return service.ask(p["question"], job["engagement_id"], job["user_id"], p.get("filters"),
                       use_cache=p.get("use_cache", True), repos=repos)


def _run_ingest(job: dict, _repos: Repositories) -> dict:
    uri = job["params"]["uri"]
    staged = job["params"].get("staged", False)
    results = ingest_path(uri, job["engagement_id"], origin="upload://" if staged else None)
    waiting = [r["source_id"] for r in results if r["status"] == "in_progress"]
    if waiting:  # finished by the other worker (then "unchanged") or, if that one died, taken over after a while
        raise TryLater(f"another import of {', '.join(waiting)} is still running")
    if staged:  # kept on failure, so a retry still finds the files; leftovers expire with the bucket lifecycle
        storage.store_for(uri).delete_folder(uri)
    return {"results": results}


def _run_purge(job: dict, _repos: Repositories) -> dict:
    return {"deleted": purge_engagement(job["engagement_id"], keep_job=job["_id"])}


HANDLERS: dict[str, Callable[[dict, Repositories], dict]] = {
    "ask": _run_ask, "ingest": _run_ingest, "purge": _run_purge}


def run_job(job_id: str, repos: Repositories | None = None) -> str:
    """Execute one delivery of a job and return its outcome. Never raises for a failure of the job itself."""
    repos = repos or get_repos()
    worker = uuid.uuid4().hex[:12]
    job = repos.jobs.get(None, job_id)
    if not job or job["status"] in TERMINAL:
        return SKIPPED
    limit_s = settings.request_deadline_s if job["kind"] == "ask" else settings.job_timeout_s
    job = repos.jobs.claim(job_id, worker, lease_until=now() + timedelta(seconds=limit_s + 30))
    if not job:
        return BUSY  # another worker holds the lease; if it died, a later redelivery takes over
    if job["attempts"] > settings.job_max_attempts:  # it keeps killing its worker (out of memory, timeout)
        repos.jobs.finish(job_id, worker, "failed", error=f"gave up after {settings.job_max_attempts} attempts")
        return FAILED

    numbers = itertools.count(job["attempts"] * 1000 + 1)  # increases across attempts

    def progress(phase: str, s: Span) -> None:
        event = {"seq": next(numbers), "at": now(), "type": phase, "step": s.name}
        if phase == "end":
            event["ms"] = round(s.ms)
        repos.jobs.add_event(job_id, event)

    token = request_id_var.set(job.get("request_id"))  # worker logs join the request that created the job
    try:
        with deadline(limit_s), report_progress(progress):
            result = HANDLERS[job["kind"]](job, repos)
        status, error, outcome = "succeeded", None, DONE
    except QuotaExhausted as e:
        result, status, error, outcome = None, "failed", str(e)[:300], FAILED
    except TRANSIENT as e:
        log.warning("job %s attempt %d failed: %s", job_id, job["attempts"], e)
        if job["attempts"] < settings.job_max_attempts:
            repos.jobs.release(job_id, worker, str(e)[:300])
            return RETRY
        result, status, error, outcome = None, "failed", _public_error(e), FAILED
    except DeadlineExceeded as e:  # trying again would spend the same time and tokens again
        result, status, error, outcome = None, "failed", f"time limit reached: {e}", FAILED
    except ValueError as e:  # unreadable or unsupported input
        result, status, error, outcome = None, "failed", str(e)[:300], FAILED
    except Exception:
        log.exception("job %s failed", job_id)
        result, status, error, outcome = None, "failed", "internal error", FAILED
    finally:
        request_id_var.reset(token)
    if not repos.jobs.finish(job_id, worker, status, result=result, error=error):
        log.warning("job %s finished after its lease expired; result discarded", job_id)
        return SKIPPED
    return outcome


def _public_error(e: Exception) -> str:
    """What the user may read. Database errors can contain host names, so they are only logged."""
    return "the database is unavailable" if isinstance(e, PyMongoError) else str(e)[:300]


def decode_push(envelope: dict) -> str | None:
    """Job ID from a Pub/Sub push request body."""
    try:
        return json.loads(base64.b64decode(envelope["message"]["data"]))["job_id"]
    except (KeyError, TypeError, ValueError):
        return None
