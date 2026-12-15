"""Model gateway: one call site for every agent, resilient to rate limits and outages.

    ModelGateway
      ├─ Provider        which API, which models (strategy; see providers.py)
      ├─ CircuitBreaker  models that are rate-limited right now, shared by all instances
      └─ RetryPolicy     how often and how long to wait

Failure handling, in order: a rate-limited model (429) is skipped until the server-suggested time and the next model in
the chain takes over; a dropped connection is retried on the same model; a 5xx or a timeout moves on; a client error
(400) fails at once. When every model is cooling down the gateway waits for the first one to come back, unless that
takes longer than a minute (a daily quota) or than the request's deadline allows (verity/deadline.py), so an abandoned
request cannot keep spending tokens.

Every call records tokens, latency and cost on the current tracing span.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .. import deadline
from ..config import settings
from ..observability.tracing import current_span
from ..shared_state import SharedState, shared_state
from .errors import LLMError, QuotaExhausted, is_network_error, is_timeout, retry_delay, status_code
from .providers import Completion, FakeProvider, Provider, make_provider

__all__ = ["CircuitBreaker", "LLMError", "ModelGateway", "RetryPolicy", "generate", "is_fake"]

log = logging.getLogger("verity.llm")

# HTTP statuses that mean "this model can't serve right now" -> try the next model in the chain.
_UNAVAILABLE = {429, 500, 502, 503, 504, 529}


@dataclass(frozen=True)
class RetryPolicy:
    rounds: int = 3  # passes over the whole model chain
    network_attempts: int = 3  # per model, for dropped connections
    network_backoff_s: float = 3.0  # grows linearly per attempt
    round_backoff_s: float = 10.0  # minimum wait between rounds, grows linearly
    default_cooldown_s: float = 30.0  # for a 429 without a suggested delay
    max_wait_s: float = 65.0  # longest wait for a model; per-minute quotas are back by then
    max_cooldown_s: float = 3600.0  # an exhausted daily quota suggests hours; look again after one


class CircuitBreaker:
    """Open while a model is rate-limited. State is shared, so one instance's 429 protects all of them."""

    def __init__(self, state: SharedState, policy: RetryPolicy):
        self._state, self._policy = state, policy

    def open_for(self, model: str) -> float:
        """Seconds until the model may be called again (0 = closed, go ahead)."""
        return max(0.0, self._state.cooldown_until(model) - time.time())

    def trip(self, model: str, suggested_s: float | None) -> float:
        wait = min(self._policy.max_cooldown_s, suggested_s or self._policy.default_cooldown_s)
        self._state.set_cooldown(model, time.time() + wait)
        return wait


class ModelGateway:
    def __init__(self, provider: Provider, state: SharedState, policy: RetryPolicy | None = None):
        self.provider = provider
        self.policy = policy or RetryPolicy()
        self.breaker = CircuitBreaker(state, self.policy)

    # ------------------------------------------------------------------ public

    def generate(self, task: str, system: str, prompt: str, schema: dict | None = None, tier: str = "fast",
                 fallback: Callable[[], Any] | None = None) -> Any:
        """Parsed JSON when a schema is given, else text. Offline (FakeProvider) returns fallback()."""
        deadline.check(f"model call '{task}'")
        if isinstance(self.provider, FakeProvider):
            return self._offline(task, prompt, fallback)
        t0 = time.perf_counter()
        done, model = self.complete(task, system, prompt, schema, tier)
        span = current_span()
        if span:
            span.record_llm(model, done.tokens_in, done.tokens_out, (time.perf_counter() - t0) * 1000)
        if not schema:
            return done.text.strip()
        try:
            return json.loads(done.text)
        except json.JSONDecodeError as e:
            raise LLMError(f"invalid JSON for task '{task}': {done.text[:200]}") from e

    def complete(self, task: str, system: str, prompt: str, schema: dict | None, tier: str) -> tuple[Completion, str]:
        """The answer and the model that gave it, after walking the fallback chain as often as the policy allows."""
        primary = self.provider.model_for(tier)
        chain = [primary] + [m for m in self.provider.fallbacks() if m != primary]
        errors: list[str] = []
        for round_ in range(self.policy.rounds):
            if round_:
                soonest = min(self.breaker.open_for(m) for m in chain)
                if soonest > self.policy.max_wait_s:
                    raise QuotaExhausted(f"quota used up for task '{task}' on {', '.join(chain)}; "
                                         f"next look in {soonest / 60:.0f} min")
                deadline.sleep(max(self.policy.round_backoff_s * round_, soonest + 0.5), "an available model")
            for model in chain:
                if self.breaker.open_for(model) > 0:
                    continue
                done = self._try(task, model, system, prompt, schema, tier, errors)
                if done:
                    if model != primary:
                        log.warning("task %s served by fallback model %s (%s)", task, model, "; ".join(errors[-3:]))
                    return done, model
        raise LLMError(f"all models unavailable for task '{task}': {'; '.join(errors[-6:]) or 'cooling down'}")

    # ------------------------------------------------------------------ internals

    def _try(self, task, model, system, prompt, schema, tier, errors) -> Completion | None:
        """One model, with retries for dropped connections. None = move on to the next model."""
        for attempt in range(self.policy.network_attempts):
            deadline.check(f"model call '{task}'")
            try:
                return self.provider.complete(model, system, prompt, schema, tier)
            except LLMError:
                raise
            except Exception as e:  # provider SDK errors -> one error type for the graph
                status, network = status_code(e), is_network_error(e)
                if status == 429:
                    wait = self.breaker.trip(model, retry_delay(e))
                    errors.append(f"{model}: 429 (cooling down {wait:.0f}s)")
                    return None
                # a dropped connection is worth repeating; a model that did not answer in time will hang again
                if network and not is_timeout(e) and attempt < self.policy.network_attempts - 1:
                    deadline.sleep(self.policy.network_backoff_s * (attempt + 1), "a retry after a dropped connection")
                    continue
                if status in _UNAVAILABLE or network:
                    errors.append(f"{model}: {status or type(e).__name__}")
                    return None
                raise LLMError(f"{self.provider.name} call failed for task '{task}' on {model}: {e}") from e
        return None

    def _offline(self, task: str, prompt: str, fallback: Callable[[], Any] | None) -> Any:
        if fallback is None:
            raise LLMError(f"fake provider has no fallback for task '{task}'")
        assert isinstance(self.provider, FakeProvider)
        self.provider.simulate()
        out = fallback()
        span = current_span()
        if span:
            # token counts are estimates; latency 0 so tokens/sec isn't reported for heuristic "generation"
            span.record_llm("fake", len(prompt) // 4, len(json.dumps(out, default=str)) // 4, 0.0)
        return out


@lru_cache(maxsize=4)
def _gateway(provider: str, state_backend: str) -> ModelGateway:
    policy = RetryPolicy(network_attempts=settings.llm_retry_attempts)
    return ModelGateway(make_provider(provider), shared_state(), policy)


def default_gateway() -> ModelGateway:
    """Process-wide gateway for the configured provider."""
    return _gateway(settings.llm_provider, settings.shared_state)


def generate(task: str, system: str, prompt: str, schema: dict | None = None, tier: str = "fast",
             fallback: Callable[[], Any] | None = None) -> Any:
    return default_gateway().generate(task, system, prompt, schema, tier, fallback)


def is_fake() -> bool:
    return settings.llm_provider == "fake"
