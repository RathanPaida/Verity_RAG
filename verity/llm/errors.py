"""Errors shared by the gateway, providers and embedders, and how to read provider SDK exceptions."""
from __future__ import annotations


class LLMError(Exception):
    """The model layer could not produce an answer. Callers map it to HTTP 502 or a retryable job failure."""


class QuotaExhausted(LLMError):
    """Every model is out for longer than anyone should wait (daily quotas). Trying again soon is pointless."""


def status_code(e: Exception) -> int | None:
    return getattr(e, "code", None) or getattr(e, "status_code", None)


def is_network_error(e: Exception) -> bool:
    return status_code(e) is None and (isinstance(e, (ConnectionError, TimeoutError))
                                       or type(e).__module__.split(".")[0] in ("httpx", "httpcore")
                                       or any(c.__name__ == "APIConnectionError" for c in type(e).__mro__))


def is_timeout(e: Exception) -> bool:
    return isinstance(e, TimeoutError) or any("Timeout" in c.__name__ for c in type(e).__mro__)


def retry_delay(e: Exception) -> float | None:
    """Server-suggested wait from a 429: google.rpc.RetryInfo (retryDelay '34s') or a Retry-After header."""
    details = getattr(e, "details", None)
    if isinstance(details, dict):
        for d in details.get("error", {}).get("details", []):
            if isinstance(d, dict) and "retryDelay" in d:
                try:
                    return float(str(d["retryDelay"]).rstrip("s"))
                except ValueError:
                    return None
    headers = getattr(getattr(e, "response", None), "headers", None)
    try:
        return float(headers["retry-after"]) if headers and "retry-after" in headers else None
    except (TypeError, ValueError):
        return None
