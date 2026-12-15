"""Request dependencies shared by the routers: caller, access check, rate limit, audit, injected collaborators."""
from __future__ import annotations

import math
from typing import Annotated, Any

from bson import ObjectId
from fastapi import Depends, HTTPException, Query
from pydantic import StringConstraints

from ..auth import Principal, authenticate, authorize
from ..config import settings
from ..jobs import JobQueue, get_queue
from ..observability.logs import request_id_var
from ..repositories import Repositories, get_repos
from ..shared_state import shared_state

EngagementId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]{3,64}$")]
EngagementQuery = Annotated[str, Query(pattern=r"^[a-z0-9-]{3,64}$")]
Limit = Annotated[int, Query(ge=1, le=500)]

Repos = Annotated[Repositories, Depends(get_repos)]
Queue = Annotated[JobQueue, Depends(get_queue)]


class Access:
    """The caller plus the two things every route must do with it: check the engagement and leave a trace."""

    def __init__(self, caller: Annotated[Principal, Depends(authenticate)], repos: Repos):
        self.caller, self.repos = caller, repos

    @property
    def user(self) -> str:
        return self.caller.user_id

    def require(self, engagement_id: str, role: str = "viewer") -> None:
        """404 for engagements the caller cannot see, 403 when their role is too low."""
        authorize(self.caller, engagement_id, role, self.repos)

    def require_admin(self) -> None:
        if not self.caller.admin:
            raise HTTPException(403, "administrators only")

    def audit(self, action: str, engagement_id: str | None, target: str | None = None, **extra: Any) -> None:
        self.repos.audit.record(self.user, action, engagement_id, target, request_id_var.get(), **extra)


Caller = Annotated[Access, Depends()]


def rate_limit(access: Caller) -> None:
    """Per person or API key, not per address: X-Forwarded-For can be forged, a verified identity cannot."""
    limit = settings.rate_limit_per_minute
    if limit <= 0:
        return
    wait = shared_state().take(f"{access.caller.kind}:{access.user}", limit)
    if wait > 0:
        seconds = max(1, math.ceil(wait))
        raise HTTPException(429, f"rate limit exceeded, retry in {seconds} s", headers={"Retry-After": str(seconds)})


RateLimited = Depends(rate_limit)


def clean(o: Any) -> Any:
    """JSON-safe copy: NaN/inf -> None, ObjectId -> str, embeddings dropped."""
    if isinstance(o, float) and not math.isfinite(o):
        return None
    if isinstance(o, ObjectId):
        return str(o)
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items() if k != "embedding"}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return o
