"""Internal routes, served only by the worker service (VERITY_ROLE=worker, or `all` in development). Nothing here
is reachable through the public load balancer; callers are Pub/Sub and Eventarc with their service account."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Response

from .. import jobs, storage
from ..auth import require_worker_invoker
from ..config import settings
from ..ingest.loaders import SUPPORTED
from .deps import Queue, Repos

log = logging.getLogger("verity.worker")
router = APIRouter(dependencies=[Depends(require_worker_invoker)], include_in_schema=False)


@router.post("/tasks/jobs")
def run_job(envelope: Annotated[dict, Body()], repos: Repos) -> Response:
    """Pub/Sub push. 2xx acknowledges the message; 503 asks for redelivery with backoff, and after the
    subscription's maximum number of attempts the message moves to the dead-letter topic."""
    job_id = jobs.decode_push(envelope)
    if not job_id:
        log.error("dropping malformed job message")  # redelivery would not fix it
        return Response(status_code=204)
    outcome = jobs.run_job(job_id, repos)
    log.info("job %s: %s", job_id, outcome, extra={"event": "job", "outcome": outcome})
    return Response(status_code=503 if outcome in (jobs.RETRY, jobs.BUSY) else 204)


@router.post("/events/gcs")
def gcs_event(body: Annotated[dict, Body()], repos: Repos, queue: Queue, ce_type: Annotated[str, Header()] = "",
              ce_id: Annotated[str | None, Header()] = None) -> dict:
    """Eventarc target for google.cloud.storage.object.v1.finalized. Objects follow gs://<bucket>/<engagement>/<file>.
    Only enqueues: Eventarc expects a fast answer, and the event ID makes redelivered events harmless."""
    if not ce_type.startswith("google.cloud.storage.object"):
        raise HTTPException(400, "not a Cloud Storage CloudEvent")
    bucket, name = body.get("bucket"), body.get("name", "")
    engagement = storage.engagement_from_object(name)
    uri = f"gs://{bucket}/{name}"
    foreign = settings.raw_sources_uri and not uri.startswith(storage.folder(settings.raw_sources_uri))
    if not bucket or not engagement or foreign or Path(name).suffix.lower() not in SUPPORTED:
        return {"skipped": name}
    job, _ = jobs.submit("ingest", engagement, "eventarc", {"uri": uri}, queue, repos, idempotency_key=ce_id)
    return {"job_id": job["_id"]}
