"""User-facing routes. Every route names the engagement it works on, checks the caller's role there and only then
touches data, through repositories that filter by engagement as well."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import db, jobs, service, storage
from ..config import settings
from ..ingest.loaders import SUPPORTED
from ..memory import store as memory
from ..observability.tracing import percentile
from ..repositories import TERMINAL
from ..retrieval.hybrid import Filters, hybrid_search
from .deps import Caller, EngagementId, EngagementQuery, Limit, Queue, RateLimited, clean

router = APIRouter()
IdempotencyKey = Annotated[str | None, Header(max_length=128, pattern=r"^[\w.:-]+$")]
STREAM_LIMIT_S = 270  # below the platform's request timeout; clients reconnect with Last-Event-ID
STREAM_POLL_S = 0.5


class FilterIn(BaseModel):
    kinds: list[str] | None = None
    owners: list[str] | None = None
    source_ids: list[str] | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None


class AskIn(BaseModel):
    engagement_id: EngagementId
    question: str = Field(min_length=5, max_length=2000)
    filters: FilterIn | None = None
    use_cache: bool = True

    def filter_dict(self) -> dict | None:
        return self.filters.model_dump(exclude_none=True) if self.filters else None


class SearchIn(BaseModel):
    engagement_id: EngagementId
    query: str = Field(min_length=1, max_length=500)
    mode: Literal["vector", "text", "hybrid"] = "hybrid"
    k: int = Field(8, ge=1, le=50)
    filters: FilterIn | None = None


class FeedbackIn(BaseModel):
    engagement_id: EngagementId
    type: Literal["preference", "client_statement", "finding_feedback", "decision", "constraint"]
    content: str = Field(min_length=3, max_length=2000)
    ttl_days: float | None = Field(None, gt=0)
    supersedes: str | None = None


class EngagementIn(BaseModel):
    engagement_id: EngagementId
    owner: str | None = Field(None, min_length=3, max_length=254)


class MemberIn(BaseModel):
    role: Literal["viewer", "analyst", "owner"]


def engagement_of(namespaced_id: str) -> str:
    """Source and chunk IDs start with their engagement (`acme:arch-overview@v1#3`)."""
    return namespaced_id.partition(":")[0]


def job_links(job: dict) -> dict:
    q = f"?engagement_id={job['engagement_id']}"
    return {"job_id": job["_id"], "kind": job["kind"], "status": job["status"],
            "status_url": f"/jobs/{job['_id']}{q}", "events_url": f"/jobs/{job['_id']}/events{q}"}


# ----------------------------------------------------------------------------- caller, engagements, access

@router.get("/me")
def me(access: Caller):
    return {"user": access.user, "admin": access.caller.admin,
            "engagements": access.caller.visible_engagements(access.repos)}


@router.get("/engagements")
def engagements(access: Caller):
    return access.caller.visible_engagements(access.repos)


@router.post("/engagements", status_code=201)
def create_engagement(body: EngagementIn, access: Caller):
    access.require_admin()
    access.repos.engagements.ensure(body.engagement_id, created_by=access.user)
    if body.owner:
        access.repos.members.set(body.engagement_id, body.owner.lower(), "owner", by=access.user)
    access.audit("engagement.create", body.engagement_id, body.owner)
    return {"engagement_id": body.engagement_id}


@router.delete("/engagements/{engagement_id}", status_code=202)
def delete_engagement(engagement_id: str, confirm: str, access: Caller, queue: Queue):
    """Delete everything stored about a client, including raw files, caches and agent checkpoints."""
    access.require_admin()
    if confirm != engagement_id or not storage.ENGAGEMENT_ID.match(engagement_id):
        raise HTTPException(400, "repeat the engagement id in `confirm` to delete it")
    access.audit("engagement.purge", engagement_id)
    job, _ = jobs.submit("purge", engagement_id, access.user, {}, queue, access.repos)
    return job_links(job)


@router.get("/engagements/{engagement_id}/members")
def members(engagement_id: str, access: Caller):
    access.require(engagement_id, "owner")
    return clean(access.repos.members.list(engagement_id))


@router.put("/engagements/{engagement_id}/members/{user_id}")
def set_member(engagement_id: str, user_id: str, body: MemberIn, access: Caller):
    access.require(engagement_id, "owner")
    access.audit("member.set", engagement_id, user_id.lower(), role=body.role)
    return clean(access.repos.members.set(engagement_id, user_id.lower(), body.role, by=access.user))


@router.delete("/engagements/{engagement_id}/members/{user_id}")
def remove_member(engagement_id: str, user_id: str, access: Caller):
    access.require(engagement_id, "owner")
    if not access.repos.members.remove(engagement_id, user_id.lower()):
        raise HTTPException(404, "not a member")
    access.audit("member.remove", engagement_id, user_id.lower())
    return {"removed": user_id.lower()}


@router.get("/engagements/{engagement_id}/audit")
def audit_log(engagement_id: str, access: Caller, limit: Limit = 100):
    access.require(engagement_id, "owner")
    return clean(access.repos.audit.list(engagement_id, limit))


# ----------------------------------------------------------------------------- sources

@router.post("/ingest", status_code=202, dependencies=[RateLimited])
async def ingest(access: Caller, queue: Queue, engagement_id: Annotated[EngagementId, Form()],
                 files: Annotated[list[UploadFile], File()], idempotency_key: IdempotencyKey = None):
    """Upload files (md/txt/html/pdf/csv/json). They are staged and ingested by a background job: parsing
    untrusted documents and embedding them has no place in the process that serves everyone else."""
    await run_in_threadpool(access.require, engagement_id, "analyst")
    if len(files) > settings.max_upload_files:
        raise HTTPException(413, f"at most {settings.max_upload_files} files per upload")
    uploads = {}
    for f in files:
        name = Path(f.filename or "upload").name
        if Path(name).suffix.lower() not in SUPPORTED and name != "manifest.json":
            raise HTTPException(415, f"unsupported file type: {name}")
        uploads[name] = await _read_limited(f, name, settings.max_upload_mb * 1024 * 1024)

    job_id = jobs.new_job_id()
    uri = storage.join(settings.staging_uri, job_id)

    def stage_and_submit() -> dict:
        store = storage.store_for(uri)
        for name, data in uploads.items():
            store.put(storage.join(uri, name), data)
        params = {"uri": uri, "staged": True, "files": sorted(uploads)}
        job, created = jobs.submit("ingest", engagement_id, access.user, params, queue, access.repos,
                                   idempotency_key, job_id=job_id)
        if created:
            access.audit("ingest", engagement_id, job_id, files=sorted(uploads))
        else:  # a repeated request: the first one's files are already being ingested
            store.delete_folder(uri)
        return job

    return job_links(await run_in_threadpool(stage_and_submit))


async def _read_limited(f: UploadFile, name: str, limit: int) -> bytes:
    """Stop at the limit instead of reading a file of any size into memory and measuring it afterwards."""
    parts, size = [], 0
    while chunk := await f.read(1024 * 1024):
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, f"{name} is larger than {limit // (1024 * 1024)} MB")
        parts.append(chunk)
    return b"".join(parts)


@router.get("/sources")
def list_sources(engagement_id: EngagementQuery, access: Caller, limit: Limit = 200,
                 status: Literal["active", "superseded", "pending", "all"] = "active"):
    access.require(engagement_id)
    return clean(access.repos.sources.list(engagement_id, None if status == "all" else status, limit))


@router.get("/sources/{source_id:path}")
def get_source(source_id: str, access: Caller):
    """Original source text - the UI highlights cited passages using chunk char offsets."""
    engagement_id = engagement_of(source_id)
    access.require(engagement_id)
    s = access.repos.sources.get(engagement_id, source_id)
    if not s:
        raise HTTPException(404, "source not found")
    access.audit("source.read", engagement_id, source_id)
    return clean(s)


@router.get("/chunks/{chunk_id:path}")
def get_chunk(chunk_id: str, access: Caller):
    engagement_id = engagement_of(chunk_id)
    access.require(engagement_id)
    c = access.repos.chunks.get(engagement_id, chunk_id)
    if not c:
        raise HTTPException(404, "chunk not found")
    access.audit("chunk.read", engagement_id, chunk_id)
    return clean(c)


# ----------------------------------------------------------------------------- retrieval & agents

@router.post("/search", dependencies=[RateLimited])
def search(body: SearchIn, access: Caller):
    access.require(body.engagement_id)
    f = Filters(engagement_id=body.engagement_id, **(body.filters.model_dump() if body.filters else {}))
    hits = clean([h.to_dict() for h in hybrid_search(body.query, f, body.k, body.mode)])
    access.audit("search", body.engagement_id, results=len(hits))
    return hits


@router.post("/ask", dependencies=[RateLimited])
def ask(body: AskIn, access: Caller):
    """Run the agents and wait for the answer, at most REQUEST_DEADLINE_S. For scripts; interactive clients use
    `POST /jobs/ask`, which survives a dropped connection and reports progress."""
    access.require(body.engagement_id, "analyst")
    access.audit("ask", body.engagement_id)
    return clean(service.ask(body.question, body.engagement_id, access.user, body.filter_dict(),
                             use_cache=body.use_cache, repos=access.repos))


# ----------------------------------------------------------------------------- jobs

@router.post("/jobs/ask", status_code=202, dependencies=[RateLimited])
def ask_job(body: AskIn, access: Caller, queue: Queue, idempotency_key: IdempotencyKey = None):
    """Start an agent run in the background. Follow it at `events_url`, read the brief at `status_url`."""
    access.require(body.engagement_id, "analyst")
    params = {"question": body.question, "filters": body.filter_dict(), "use_cache": body.use_cache}
    job, created = jobs.submit("ask", body.engagement_id, access.user, params, queue, access.repos, idempotency_key)
    if created:
        access.audit("ask", body.engagement_id, job["_id"])
    return job_links(job)


@router.get("/jobs")
def list_jobs(engagement_id: EngagementQuery, access: Caller, limit: Limit = 20):
    access.require(engagement_id)
    return clean(access.repos.jobs.list(engagement_id, limit))


@router.get("/jobs/{job_id}")
def get_job(job_id: str, engagement_id: EngagementQuery, access: Caller):
    access.require(engagement_id)
    job = access.repos.jobs.get(engagement_id, job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return clean({k: job.get(k) for k in ("_id", "kind", "engagement_id", "user_id", "status", "attempts", "events",
                                          "result", "error", "created_at", "finished_at")})


@router.get("/jobs/{job_id}/events")
async def job_events(job_id: str, engagement_id: EngagementQuery, access: Caller, request: Request,
                     last_event_id: Annotated[int, Header()] = 0):
    """Server-sent events: one `step` per agent node start/end, then `done`. Progress is read from the job
    document, so it does not matter which instance serves the stream or runs the job."""
    await run_in_threadpool(access.require, engagement_id)
    progress = access.repos.jobs.progress
    if not await run_in_threadpool(progress, engagement_id, job_id):
        raise HTTPException(404, "job not found")

    async def stream() -> AsyncIterator[str]:
        last, started, beat = last_event_id, time.monotonic(), time.monotonic()
        while time.monotonic() - started < STREAM_LIMIT_S and not await request.is_disconnected():
            job = await run_in_threadpool(progress, engagement_id, job_id)
            if not job:  # purged while streaming
                return
            for e in job["events"]:
                if e["seq"] > last:
                    last = e["seq"]
                    yield _sse("step", e, last)
            if job["status"] in TERMINAL:
                yield _sse("done", {"status": job["status"], "error": job["error"]})
                return
            if time.monotonic() - beat > 15:  # keeps proxies from closing an idle connection
                beat = time.monotonic()
                yield ": keep-alive\n\n"
            await asyncio.sleep(STREAM_POLL_S)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sse(event: str, data: dict, event_id: int | None = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(jsonable_encoder(data))}\n\n"


# ----------------------------------------------------------------------------- runs & metrics

@router.get("/runs")
def list_runs(engagement_id: EngagementQuery, access: Caller, limit: Limit = 20):
    access.require(engagement_id)
    return clean(access.repos.runs.list(engagement_id, limit))


@router.get("/runs/{run_id}")
def get_run(run_id: str, engagement_id: EngagementQuery, access: Caller):
    access.require(engagement_id)
    r = access.repos.runs.get(engagement_id, run_id)
    if not r:
        raise HTTPException(404, "run not found")
    access.audit("run.read", engagement_id, run_id)
    return clean(r)


@router.get("/metrics")
def metrics(engagement_id: EngagementQuery, access: Caller, hours: Annotated[float, Query(gt=0, le=720)] = 24 * 7):
    """LLM-native metrics over recent runs: latency percentiles, cost/request, tokens/sec, per-node breakdown."""
    access.require(engagement_id)
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    match = {"engagement_id": engagement_id, "created_at": {"$gte": since}}
    runs = list(db.runs().find(match, {"totals": 1, "status": 1}))
    if not runs:
        return {"runs": 0}
    lat = [r["totals"]["latency_ms"] for r in runs]
    statuses: dict[str, int] = {}
    for r in runs:
        statuses[r.get("status") or "unknown"] = statuses.get(r.get("status") or "unknown", 0) + 1
    nodes = list(db.runs().aggregate([
        {"$match": match}, {"$unwind": "$spans"},
        {"$group": {"_id": "$spans.name", "calls": {"$sum": 1}, "avg_ms": {"$avg": "$spans.ms"},
                    "avg_tokens_in": {"$avg": "$spans.tokens_in"}, "avg_tokens_out": {"$avg": "$spans.tokens_out"},
                    "total_cost_usd": {"$sum": "$spans.cost_usd"}}},
        {"$sort": {"avg_ms": -1}}]))
    return clean({
        "runs": len(runs), "status": statuses,
        "latency_ms": {"p50": percentile(lat, 50), "p95": percentile(lat, 95), "max": max(lat)},
        "cost_per_request_usd": sum(r["totals"]["cost_usd"] for r in runs) / len(runs),
        "total_cost_usd": sum(r["totals"]["cost_usd"] for r in runs),
        "avg_output_tokens_per_sec": sum(r["totals"]["output_tokens_per_sec"] for r in runs) / len(runs),
        "avg_tokens_per_request": sum(r["totals"]["tokens_in"] + r["totals"]["tokens_out"] for r in runs) / len(runs),
        "nodes": nodes,
    })


# ----------------------------------------------------------------------------- memory

@router.post("/feedback", dependencies=[RateLimited])
def feedback(body: FeedbackIn, access: Caller):
    """Analyst feedback / client statements become engagement memory that shapes the next brief."""
    access.require(body.engagement_id, "analyst")
    try:
        m = memory.remember(body.engagement_id, access.user, body.type, body.content, body.ttl_days, body.supersedes)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    access.audit("memory.create", body.engagement_id, m["id"])
    return clean(m)


@router.get("/memories")
def memories(engagement_id: EngagementQuery, access: Caller, limit: Limit = 200,
             status: Literal["active", "superseded", "deleted", "all"] = "active"):
    access.require(engagement_id)
    return clean(access.repos.memories.list(engagement_id, None if status == "all" else status, limit))


@router.delete("/memories/{memory_id}")
def delete_memory(memory_id: str, engagement_id: EngagementQuery, access: Caller):
    access.require(engagement_id, "analyst")
    if not memory.forget(engagement_id, memory_id):
        raise HTTPException(404, "memory not found")
    access.audit("memory.delete", engagement_id, memory_id)
    return {"deleted": memory_id}


# ----------------------------------------------------------------------------- evaluation

@router.get("/eval/history")
def eval_history(engagement_id: EngagementQuery, access: Caller, limit: Limit = 10):
    access.require(engagement_id)
    cur = db.eval_runs().find({"engagement_id": engagement_id}, {"summary": 1, "config": 1, "created_at": 1})
    return clean(list(cur.sort("created_at", -1).limit(limit)))


dev_router = APIRouter()  # mounted only with ENABLE_EVAL_API (off in production)


class EvalIn(BaseModel):
    engagement_id: EngagementId
    modes: list[Literal["vector", "text", "hybrid"]] = ["vector", "text", "hybrid"]
    k: int = Field(5, ge=1, le=20)
    agent: bool = False
    judge: bool = False


@dev_router.post("/eval", dependencies=[RateLimited])
def run_eval(body: EvalIn, access: Caller):
    """The golden set inside one request. With real models it takes about half an hour, so production runs it
    as the `verity-eval` Cloud Run job instead."""
    from eval.run_eval import run

    access.require_admin()
    return clean(run(body.engagement_id, list(body.modes), body.k, body.agent, body.judge))
