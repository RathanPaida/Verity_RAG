"""HTTP middleware: request context, access log and security headers. Rate limiting is a route dependency
(api/deps.py) instead, because it has to know who is calling."""
from __future__ import annotations

import logging
import re
import time
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ..observability.logs import request_id_var, trace_var

access_log = logging.getLogger("verity.access")

_RID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
_DOCS = ("/docs", "/redoc", "/openapi.json")  # Swagger UI loads its assets from a CDN


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Assigns a request ID (honours a well-formed inbound X-Request-ID), binds the Cloud Trace ID for log
    correlation, adds security headers and writes one structured access-log line per request."""

    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get("x-request-id", "")
        rid = rid if _RID.match(rid) else uuid.uuid4().hex[:16]
        trace = request.headers.get("x-cloud-trace-context", "").split("/")[0] or None
        t_rid, t_trace = request_id_var.set(rid), trace_var.set(trace)
        t0 = time.perf_counter()
        status = 500
        try:
            try:
                response = await call_next(request)
            except Exception:
                # Never leak stack traces to clients; the request ID links the response to the logged traceback.
                logging.getLogger("verity.api").exception("unhandled error on %s %s", request.method,
                                                          request.url.path)
                response = JSONResponse({"detail": "internal error", "request_id": rid}, status_code=500)
            status = response.status_code
        finally:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            if request.url.path not in ("/healthz", "/readyz"):  # keep probe noise out of the logs
                access_log.info("%s %s %s %.0fms", request.method, request.url.path, status, ms,
                                extra={"httpRequest": {"requestMethod": request.method,
                                                       "requestUrl": request.url.path, "status": status,
                                                       "latency": f"{ms / 1000:.3f}s"}})
            request_id_var.reset(t_rid)
            trace_var.reset(t_trace)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith(_DOCS):
            response.headers["Content-Security-Policy"] = _CSP
        if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response
