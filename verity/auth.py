"""Who is calling, and which engagements they may use.

Identity (first match wins):
  1. Identity-Aware Proxy: the load balancer signs `X-Goog-IAP-JWT-Assertion` (ES256). The signature, audience,
     issuer and expiry are verified here, so a request that bypasses the proxy cannot forge a user.
  2. API keys for scripts and services. VERITY_API_KEYS stores only SHA-256 hashes, each bound to a user name,
     a role and a list of engagements. VERITY_API_KEY is a single admin key for bootstrap / break-glass.
  3. No authentication configured: everyone is the local admin. Refused in production (config.problems).

Authorization: admins see everything; everyone else needs a role on the engagement, either from their API key
or from the `engagement_members` list. An engagement the caller may not see answers 404, not 403, so its
existence (a client name) does not leak.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass
from functools import lru_cache

from fastapi import HTTPException, Request

from .config import settings
from .repositories import ROLES, Repositories

log = logging.getLogger("verity.auth")

IAP_HEADER = "x-goog-iap-jwt-assertion"
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_KEYS_URL = "https://www.gstatic.com/iap/verify/public_key"
_KEYS_TTL_S = 3600.0


@dataclass(frozen=True)
class Principal:
    user_id: str
    kind: str  # iap | api_key | dev | service
    admin: bool = False
    engagements: tuple[str, ...] = ()  # engagements granted by the credential itself (API keys)

    def role_on(self, engagement_id: str, repos: Repositories) -> str | None:
        if self.admin or "*" in self.engagements:
            return "owner"
        if engagement_id in self.engagements:
            return "analyst"
        return repos.members.role_of(engagement_id, self.user_id) if self.kind == "iap" else None

    def visible_engagements(self, repos: Repositories) -> list[str]:
        if self.admin or "*" in self.engagements:
            return repos.engagements.all_ids()
        return sorted(set(self.engagements) | set(
            repos.members.engagements_of(self.user_id) if self.kind == "iap" else ()))


DEV = Principal("dev", "dev", admin=True)


def authorize(principal: Principal, engagement_id: str, role: str, repos: Repositories) -> None:
    """Raise unless the principal holds at least `role` on the engagement."""
    held = principal.role_on(engagement_id, repos)
    if held is None:
        raise HTTPException(404, "engagement not found")
    if ROLES.index(held) < ROLES.index(role):
        raise HTTPException(403, f"needs the {role} role on this engagement (you are {held})")


# ----------------------------------------------------------------------------- credentials

class _KeyCache:
    """Google rotates IAP's signing keys; fetch them at most once an hour (or when a new key ID appears)."""

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}
        self._at = 0.0
        self._lock = threading.Lock()

    def get(self, kid: str | None) -> dict[str, str]:
        with self._lock:
            stale = time.monotonic() - self._at > _KEYS_TTL_S
            if stale or (kid and kid not in self._keys and time.monotonic() - self._at > 30):
                self._keys, self._at = _fetch_iap_keys(), time.monotonic()
            return self._keys


def _fetch_iap_keys() -> dict[str, str]:
    with urllib.request.urlopen(IAP_KEYS_URL, timeout=5) as r:  # noqa: S310 - constant https URL
        return json.loads(r.read())


_iap_keys = _KeyCache()


def verify_iap(assertion: str) -> Principal:
    from google.auth import exceptions as gexc
    from google.auth import jwt

    try:
        kid = jwt.decode_header(assertion).get("kid")
        claims = jwt.decode(assertion, certs=_iap_keys.get(kid), audience=settings.iap_audience)
    except (ValueError, gexc.GoogleAuthError) as e:
        log.warning("rejected IAP assertion: %s", e)
        raise HTTPException(401, "invalid identity assertion") from e
    if claims.get("iss") != IAP_ISSUER or not claims.get("email"):
        raise HTTPException(401, "invalid identity assertion")
    email = str(claims["email"]).lower()
    return Principal(email, "iap", admin=email in {a.lower() for a in settings.admin_users})


@lru_cache(maxsize=4)
def _parse_keys(raw: str) -> dict[str, Principal]:
    return {e["sha256"]: Principal(e["user"], "api_key", admin=e.get("role") == "admin",
                                   engagements=tuple(e["engagements"])) for e in json.loads(raw)} if raw else {}


def verify_api_key(key: str) -> Principal | None:
    digest = hashlib.sha256(key.encode()).hexdigest()
    found = _parse_keys(settings.api_keys_json).get(digest)
    if found:
        return found
    if settings.api_key and hmac.compare_digest(key.encode(), settings.api_key.encode()):
        return Principal("api-key-admin", "api_key", admin=True)
    return None


def authenticate(request: Request) -> Principal:
    """FastAPI dependency: the calling principal, or 401."""
    if not settings.auth_enabled():
        return DEV
    assertion = request.headers.get(IAP_HEADER)
    if assertion and settings.iap_audience:
        principal = verify_iap(assertion)
    else:
        key = request.headers.get("x-api-key")
        found = verify_api_key(key) if key else None
        if not found:
            raise HTTPException(401, "missing or invalid credentials")
        principal = found
    request.state.principal = principal
    return principal


# ----------------------------------------------------------------------------- internal (worker) routes

def _unverified_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, binascii.Error, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def require_worker_invoker(request: Request) -> str:
    """Second lock on the internal service. Cloud Run already verified the OIDC token (IAM `run.invoker`) and
    forwards it with the signature stripped, so only its claims are read here: the caller must be one of the
    configured service accounts. Protects against an accidental `allUsers` invoker binding."""
    if not settings.worker_invokers:
        return "local"  # refused in production (config.problems)
    auth = request.headers.get("authorization", "")
    email = _unverified_claims(auth[7:]).get("email") if auth.lower().startswith("bearer ") else None
    if email not in settings.worker_invokers:
        raise HTTPException(403, "not an allowed invoker")
    return str(email)
