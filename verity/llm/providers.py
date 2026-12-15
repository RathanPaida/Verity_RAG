"""Model providers behind one interface (strategy pattern). A provider makes exactly one call; choosing models,
retrying, cooling down and falling back is the gateway's job.

    GeminiProvider        Gemini on Vertex AI or the Gemini Developer API
    ClaudeVertexProvider  Claude on Vertex AI
    ClaudeBedrockProvider Claude on Amazon Bedrock
    FakeProvider          offline: the caller's deterministic heuristic, optionally with simulated latency
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .. import deadline
from ..config import Settings, settings
from .errors import LLMError


@dataclass(frozen=True)
class Completion:
    text: str
    tokens_in: int
    tokens_out: int


class Provider(ABC):
    name: str

    def __init__(self, cfg: Settings = settings):
        self.cfg = cfg

    @abstractmethod
    def model_for(self, tier: str) -> str: ...

    def fallbacks(self) -> list[str]:
        """Models to try, in order, when the primary is rate-limited or down."""
        return []

    @abstractmethod
    def complete(self, model: str, system: str, prompt: str, schema: dict | None, tier: str) -> Completion: ...

    def timeout_ms(self, tier: str) -> int:
        """Limit for one call: by kind of task, and never more than the request has left."""
        return deadline.cap_timeout_ms(self.cfg.llm_timeout_ms if tier == "strong" else self.cfg.llm_fast_timeout_ms)


class GeminiProvider(Provider):
    name = "gemini"

    def model_for(self, tier: str) -> str:
        return self.cfg.model_strong if tier == "strong" else self.cfg.model_fast

    def fallbacks(self) -> list[str]:
        return self.cfg.model_fallbacks

    def complete(self, model, system, prompt, schema, tier):
        from google.genai import types

        from .google_client import gemini_client

        cfg = types.GenerateContentConfig(
            system_instruction=system,
            http_options=types.HttpOptions(timeout=self.timeout_ms(tier)))
        if model.startswith("gemini-3"):
            # Gemini 3 is tuned for the default temperature; control depth with the thinking level instead.
            # Inner agent steps (plan / ReAct / verify) think less for latency; analyst & writer use the default.
            if tier == "fast":
                cfg.thinking_config = types.ThinkingConfig(
                    thinking_level=types.ThinkingLevel(self.cfg.fast_thinking_level.upper()))
        else:
            cfg.temperature = 0.2
        if schema:
            cfg.response_mime_type = "application/json"
            cfg.response_json_schema = schema
        resp = gemini_client().models.generate_content(model=model, contents=prompt, config=cfg)
        um = resp.usage_metadata
        # Thinking tokens are billed as output tokens.
        out = (um.candidates_token_count or 0) + (getattr(um, "thoughts_token_count", 0) or 0)
        return Completion(resp.text or "", um.prompt_token_count or 0, out)


class _ClaudeProvider(Provider):
    """Messages API surface shared by every platform that serves Claude; subclasses only build the client."""

    MAX_TOKENS = 16000  # non-streaming: stays below the SDK's HTTP timeout

    @abstractmethod
    def client(self) -> Any: ...

    def complete(self, model, system, prompt, schema, tier):
        import anthropic

        config: dict[str, Any] = {"effort": self.cfg.claude_effort}
        if schema:
            config["format"] = {"type": "json_schema", "schema": schema}
        # retries belong to the gateway, which knows the deadline and the other models
        client = self.client().with_options(timeout=self.timeout_ms(tier) / 1000, max_retries=0)
        try:
            resp = client.messages.create(model=model, max_tokens=self.MAX_TOKENS, system=system,
                                          messages=[{"role": "user", "content": prompt}], output_config=config)
        except (anthropic.BadRequestError, anthropic.AuthenticationError, anthropic.PermissionDeniedError,
                anthropic.NotFoundError) as e:  # retrying cannot help; 429, 5xx and network errors go to the gateway
            raise LLMError(f"Claude error {e.status_code}: {e.message}") from e
        if resp.stop_reason == "refusal":
            raise LLMError("model declined the request")
        if resp.stop_reason == "max_tokens":
            raise LLMError("model output was truncated (max_tokens)")
        text = "".join(b.text for b in resp.content if b.type == "text")
        return Completion(text, resp.usage.input_tokens, resp.usage.output_tokens)


class ClaudeVertexProvider(_ClaudeProvider):
    name = "claude"

    def model_for(self, tier: str) -> str:
        return self.cfg.claude_model

    @lru_cache(maxsize=1)  # noqa: B019 - one provider instance per process
    def client(self) -> Any:
        from anthropic import AnthropicVertex

        return AnthropicVertex(project_id=self.cfg.gcp_project, region=self.cfg.claude_region)


class ClaudeBedrockProvider(_ClaudeProvider):
    """Claude in Amazon Bedrock (Messages API endpoint). AWS credentials come from the default chain:
    an IAM role on ECS/Lambda, a profile locally. Needs `pip install verity[aws]`."""
    name = "bedrock"

    def model_for(self, tier: str) -> str:
        return self.cfg.bedrock_model

    @lru_cache(maxsize=1)  # noqa: B019
    def client(self) -> Any:
        from anthropic import AnthropicBedrockMantle

        return AnthropicBedrockMantle(aws_region=self.cfg.aws_region)


class FakeProvider(Provider):
    """Runs the caller's heuristic instead of a model. FAKE_LLM_LATENCY_MS simulates model latency, so
    concurrency changes can be measured without spending quota (scripts/bench_agent.py)."""
    name = "fake"

    def model_for(self, tier: str) -> str:
        return "fake"

    def complete(self, model, system, prompt, schema, tier):  # pragma: no cover - answered by the gateway
        raise LLMError("the fake provider has no model; pass a fallback")

    def simulate(self) -> None:
        if self.cfg.fake_llm_latency_ms > 0:
            time.sleep(self.cfg.fake_llm_latency_ms / 1000)


PROVIDERS: dict[str, type[Provider]] = {p.name: p for p in
                                        (GeminiProvider, ClaudeVertexProvider, ClaudeBedrockProvider, FakeProvider)}


def make_provider(name: str, cfg: Settings = settings) -> Provider:
    try:
        return PROVIDERS[name](cfg)
    except KeyError:
        raise LLMError(f"unknown LLM_PROVIDER {name!r} ({' | '.join(PROVIDERS)})") from None
