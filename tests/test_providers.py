"""Model providers against stand-in clients: what we send, and how we read what comes back.
They prove our side of the contract, not the provider's."""
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from verity import deadline
from verity.config import settings
from verity.llm import gateway, google_client, providers
from verity.llm.errors import LLMError
from verity.shared_state import MemoryState

SCHEMA = {"type": "object"}


# ----------------------------------------------------------------------------- Claude (Vertex AI, Bedrock)

def claude_reply(text='{"ok": true}', stop_reason="end_turn"):
    return SimpleNamespace(stop_reason=stop_reason, usage=SimpleNamespace(input_tokens=11, output_tokens=7), content=[
        SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)])


class FakeClaude:
    def __init__(self, reply):
        self.reply, self.sent, self.options = reply, {}, {}
        self.messages = self

    def with_options(self, **options):
        self.options = options
        return self

    def create(self, **request):
        self.sent = request
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def bedrock(monkeypatch, reply) -> tuple[providers.Provider, FakeClaude]:
    fake = FakeClaude(reply)
    monkeypatch.setattr(providers.ClaudeBedrockProvider, "client", lambda self: fake)
    return providers.make_provider("bedrock"), fake


def api_error(cls, status, headers=None):
    response = httpx2.Response(status, headers=headers, request=httpx2.Request("POST", "https://bedrock.example"))
    return cls("nope", response=response, body=None)


def test_bedrock_request_and_reply(monkeypatch):
    provider, fake = bedrock(monkeypatch, claude_reply())
    with deadline.deadline(30):
        done = provider.complete(provider.model_for("strong"), "be strict", "question", SCHEMA, "strong")
    assert done == providers.Completion('{"ok": true}', 11, 7)
    assert fake.sent["model"] == "anthropic.claude-opus-5-5" and fake.sent["system"] == "be strict"
    assert fake.sent["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}}
    assert not {"temperature", "top_p", "thinking"} & set(fake.sent)  # rejected by current models
    assert fake.options["max_retries"] == 0 and 28 < fake.options["timeout"] <= 30  # what is left of the deadline


@pytest.mark.parametrize("reply,message", [
    (claude_reply(stop_reason="refusal"), "declined"),
    (claude_reply(stop_reason="max_tokens"), "truncated"),
    (api_error(anthropic.BadRequestError, 400), "Claude error 400"),
])
def test_claude_failures_that_retrying_cannot_fix(monkeypatch, reply, message):
    provider, fake = bedrock(monkeypatch, reply)
    with pytest.raises(LLMError, match=message):
        gateway.ModelGateway(provider, MemoryState()).generate("t", "s", "p")


def test_claude_rate_limit_cools_the_model_down(monkeypatch):
    provider, _ = bedrock(monkeypatch, api_error(anthropic.RateLimitError, 429, {"retry-after": "17"}))
    gw = gateway.ModelGateway(provider, MemoryState(), gateway.RetryPolicy(rounds=1))
    with pytest.raises(LLMError, match="all models unavailable"):
        gw.generate("t", "s", "p")
    assert 16 < gw.breaker.open_for("anthropic.claude-opus-5-5") <= 17


def test_claude_clients_use_the_configured_platform(monkeypatch):
    seen = {}
    monkeypatch.setattr(anthropic, "AnthropicBedrockMantle", lambda **k: seen.update(bedrock=k))
    monkeypatch.setattr(anthropic, "AnthropicVertex", lambda **k: seen.update(vertex=k))
    monkeypatch.setattr(settings, "gcp_project", "proj")
    providers.ClaudeBedrockProvider().client()
    providers.ClaudeVertexProvider().client()
    assert seen == {"bedrock": {"aws_region": settings.aws_region},
                    "vertex": {"project_id": "proj", "region": "global"}}


# ----------------------------------------------------------------------------- Gemini

def test_gemini_request_and_billing(monkeypatch):
    sent = {}

    def generate_content(model, contents, config):
        sent.update(model=model, config=config)
        return SimpleNamespace(text="ok", usage_metadata=SimpleNamespace(
            prompt_token_count=5, candidates_token_count=3, thoughts_token_count=4))

    monkeypatch.setattr(google_client, "gemini_client",
                        lambda: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    provider = providers.make_provider("gemini")
    with deadline.deadline(20):
        done = provider.complete("gemini-3.8-flash", "s", "p", SCHEMA, "fast")
    assert done == providers.Completion("ok", 5, 7)  # thinking tokens are billed as output
    cfg = sent["config"]
    assert cfg.response_json_schema == SCHEMA and cfg.thinking_config and cfg.temperature is None
    assert 18_000 < cfg.http_options.timeout <= 20_000


def test_unknown_provider_is_a_clear_error():
    with pytest.raises(LLMError, match="unknown LLM_PROVIDER 'gpt'"):
        providers.make_provider("gpt")
