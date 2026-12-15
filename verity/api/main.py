"""Verity web application (FastAPI).

VERITY_ROLE decides what a deployment serves:
    api     web UI and REST API, behind the load balancer and Identity-Aware Proxy
    worker  background jobs and storage events, internal only
    all     both in one process, for development
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pymongo.errors import PyMongoError

from .. import db
from ..config import settings
from ..deadline import DeadlineExceeded
from ..ingest.pipeline import ingest_path
from ..llm.errors import LLMError
from ..observability.logs import configure_logging, request_id_var
from ..retrieval.hybrid import SearchUnavailable, backends
from . import routes, worker
from .middleware import RequestContextMiddleware

VERSION = "2.0.0"
log = logging.getLogger("verity.api")
STATIC = Path(__file__).parent / "static"
SAMPLE = Path(__file__).resolve().parents[2] / "data" / "sample"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    problems = settings.problems()
    if problems:
        for p in problems:
            log.error("config: %s", p)
        if settings.env == "production":
            raise RuntimeError("refusing to start with invalid production configuration: " + "; ".join(problems))
    log.info("starting verity", extra={"config": settings.summary()})
    if db.is_mock():
        db.ensure_indexes(settings.embedding_dim, wait=False, log=log.info)
    if settings.auto_ingest_sample and SAMPLE.exists() and \
            db.sources().count_documents({"engagement_id": settings.demo_engagement}) == 0:
        log.info("AUTO_INGEST_SAMPLE: ingesting %s", SAMPLE)
        ingest_path(SAMPLE, settings.demo_engagement)
    yield
    log.info("shutting down: closing MongoDB client")
    db.close()


# ----------------------------------------------------------------------------- probes (both roles, no sign-in)

ops = APIRouter()


@ops.get("/healthz", include_in_schema=False)
def healthz():
    """Liveness: the process is up. No dependency checks, so a slow database never restarts healthy instances."""
    return {"ok": True}


@ops.get("/readyz", include_in_schema=False)
def readyz():
    """Startup probe: configuration valid, MongoDB reachable and, where local search is not allowed as a
    substitute, the search indexes queryable. A revision that cannot answer questions never gets traffic."""
    checks: dict = {"config": not settings.problems()}
    try:
        checks["mongo_ms"] = db.ping()
        if not settings.allow_search_fallback:
            checks["missing_search_indexes"] = db.missing_search_indexes()
    except PyMongoError as e:
        checks["mongo_error"] = type(e).__name__
    ok = checks["config"] and "mongo_error" not in checks and not checks.get("missing_search_indexes")
    return JSONResponse({"ready": ok, **checks}, status_code=200 if ok else 503)


@ops.get("/version")
def version():
    return settings.summary() | {"version": VERSION}


# ----------------------------------------------------------------------------- UI

ui = APIRouter()


@ui.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@ui.get("/health")
def health():
    """What the UI needs to know before sign-in."""
    auth = "iap" if settings.iap_audience else "api_key" if settings.auth_enabled() else "none"
    return {"ok": True, "llm": settings.llm_provider, "embeddings": settings.embedding_provider,
            "mongo": "mongomock" if db.is_mock() else "atlas", "retrieval_backends": backends(),
            "auth": auth, "eval_api": settings.enable_eval_api, "demo_engagement": settings.demo_engagement}


# ----------------------------------------------------------------------------- errors

def _error(status: int, detail: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"detail": detail, "request_id": request_id_var.get()}, status_code=status, headers=headers)


async def llm_error(_request: Request, exc: Exception) -> JSONResponse:
    log.warning("upstream model error: %s", exc)
    return _error(502, "model provider unavailable, retry later")


async def deadline_error(_request: Request, exc: Exception) -> JSONResponse:
    log.warning("deadline exceeded: %s", exc)
    return _error(504, "this took longer than the time limit; use POST /jobs/ask for long runs")


async def unavailable(_request: Request, exc: Exception) -> JSONResponse:
    """Database or search tier down. Details such as host names only go to the log."""
    log.error("dependency unavailable: %s", exc, extra={"event": "dependency_unavailable"})
    return _error(503, "a backing service is unavailable, retry later", {"Retry-After": "10"})


def create_app(role: str | None = None) -> FastAPI:
    role = role or settings.role
    app = FastAPI(title="Verity", version=VERSION, description="Evidence-grounded due-diligence agents",
                  lifespan=lifespan)
    app.include_router(ops)
    if role in ("api", "all"):
        app.mount("/static", StaticFiles(directory=STATIC), name="static")
        app.include_router(ui)
        app.include_router(routes.router)
        if settings.enable_eval_api:
            app.include_router(routes.dev_router)
    if role in ("worker", "all"):
        app.include_router(worker.router)
    app.add_exception_handler(LLMError, llm_error)
    app.add_exception_handler(DeadlineExceeded, deadline_error)
    app.add_exception_handler(SearchUnavailable, unavailable)
    app.add_exception_handler(PyMongoError, unavailable)
    # Starlette runs the last-added middleware first: request context wraps everything
    if settings.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                           allow_methods=["GET", "POST", "PUT", "DELETE"],
                           allow_headers=["Content-Type", "X-API-Key", "X-Request-ID", "Idempotency-Key"])
    app.add_middleware(RequestContextMiddleware)
    return app


app = create_app()
