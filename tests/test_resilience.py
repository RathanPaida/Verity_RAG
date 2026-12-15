"""Time budgets, shared rate limits and the gateway under a rate-limit storm."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from verity import deadline
from verity.config import settings
from verity.llm import gateway
from verity.llm.errors import LLMError, QuotaExhausted
from verity.llm.providers import Completion, Provider, make_provider
from verity.shared_state import MemoryState, MongoState, TokenBucket


class Flaky(Provider):
    name = "flaky"

    def __init__(self, error: Exception, latency_s: float = 0.0):
        super().__init__()
        self.error, self.latency_s, self.calls = error, latency_s, 0

    def model_for(self, tier):
        return "primary"

    def fallbacks(self):
        return ["backup"]

    def complete(self, model, system, prompt, schema, tier):
        self.calls += 1
        time.sleep(self.latency_s)
        if self.error:
            raise self.error
        return Completion("ok", 1, 1)


class RateLimited(Exception):
    code = 429
    details = {"error": {"details": [{"retryDelay": "40s"}]}}


def test_rate_limit_storm_stops_at_the_deadline():
    """Every model answers 429 with a 40 s delay. Waiting would outlast the request, so the gateway gives up at
    once instead of sleeping for minutes and calling models nobody waits for any more."""
    gw = gateway.ModelGateway(Flaky(RateLimited()), MemoryState())
    t0 = time.monotonic()
    with deadline.deadline(5), pytest.raises(deadline.DeadlineExceeded):
        gw.generate("t", "sys", "prompt")
    assert time.monotonic() - t0 < 1 and gw.provider.calls == 2


@pytest.fixture()
def gemini_server(monkeypatch):
    """The real SDK talking to a local server on which models named "hang-..." accept the request and never answer."""
    from verity.llm import google_client

    requests, release = [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path.split("/")[-1].split(":")[0])
            if requests[-1].startswith("hang"):
                release.wait(30)
                return
            body = json.dumps({"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": {
                "promptTokenCount": 1, "candidatesTokenCount": 1}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args): ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "gemini_backend", "api")
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    google_client.gemini_client.cache_clear()
    yield requests
    google_client.gemini_client.cache_clear()
    release.set()
    server.shutdown()


def test_hanging_model_is_replaced_after_one_timeout(gemini_server, monkeypatch):
    """Seen in the evaluation: the SDK's hidden retries turned one silent connection into minutes of waiting."""
    monkeypatch.setattr(settings, "model_fast", "hang-primary")
    monkeypatch.setattr(settings, "model_fallbacks", ["backup"])
    monkeypatch.setattr(settings, "llm_fast_timeout_ms", 1000)
    gw = gateway.ModelGateway(make_provider("gemini"), MemoryState())
    t0 = time.monotonic()
    assert gw.generate("t", "s", "p") == "ok"
    assert gemini_server == ["hang-primary", "backup"] and time.monotonic() - t0 < 10


def test_hanging_model_cannot_outlast_the_deadline(gemini_server, monkeypatch):
    monkeypatch.setattr(settings, "model_fast", "hang-primary")
    monkeypatch.setattr(settings, "model_fallbacks", [])
    gw = gateway.ModelGateway(make_provider("gemini"), MemoryState())
    t0 = time.monotonic()
    with deadline.deadline(2), pytest.raises(deadline.DeadlineExceeded):
        gw.generate("t", "s", "p")
    assert gemini_server == ["hang-primary"] and time.monotonic() - t0 < 10


def test_exhausted_daily_quota_is_not_waited_for():
    """Seen with the free tier: "retry in 56581s". The model stays out of the way while another one serves; when it
    is the only one, the caller hears so at once instead of after three rounds of waiting."""
    class DailyQuota(Exception):
        code = 429
        details = {"error": {"details": [{"retryDelay": "56581s"}]}}

    class OneExhausted(Flaky):
        def complete(self, model, *args):
            self.calls += 1
            if model == "primary":
                raise DailyQuota
            return Completion("ok", 1, 1)

    gw = gateway.ModelGateway(OneExhausted(DailyQuota()), MemoryState())
    assert [gw.generate("t", "s", "p") for _ in range(3)] == ["ok"] * 3
    assert gw.provider.calls == 4 and gw.breaker.open_for("primary") > 3000  # asked once, then left alone

    gw = gateway.ModelGateway(Flaky(DailyQuota()), MemoryState())
    t0 = time.monotonic()
    with pytest.raises(QuotaExhausted, match="next look in 60 min"):
        gw.generate("t", "s", "p")
    assert time.monotonic() - t0 < 1 and gw.provider.calls == 2


def test_one_instances_rate_limit_protects_the_others():
    shared = MemoryState()  # stands in for MongoDB, which integration tests cover
    a, b = (gateway.ModelGateway(Flaky(RateLimited()), shared, gateway.RetryPolicy(rounds=1)) for _ in range(2))
    for gw in (a, b):
        with pytest.raises(LLMError):
            gw.generate("t", "sys", "prompt")
    assert a.provider.calls == 2 and b.provider.calls == 0


def test_nested_deadlines_only_shorten():
    with deadline.deadline(10):
        with deadline.deadline(100):
            assert deadline.remaining() <= 10
        with deadline.deadline(1):
            assert deadline.remaining() <= 1
        assert deadline.remaining() > 5
    assert deadline.remaining() is None


def test_token_bucket_key_spraying_does_not_reset_an_active_caller():
    b = TokenBucket(60, burst=1, max_keys=100)
    assert b.take("attacker", now=0) == 0
    for i in range(1000):
        b.take(f"random-{i}", now=0)
        assert b.take("attacker", now=0) > 0
    assert len(b._buckets) <= 100


def test_shared_sliding_window(mdb):
    """Two states = two instances: they must count together, and a minute boundary must not double the budget."""
    a, b = MongoState(), MongoState()
    t = 600.0 + 50  # late in a minute
    assert [s.take("ana", 4, now=t) for s in (a, b, a, b)] == [0, 0, 0, 0]
    assert a.take("ana", 4, now=t) > 0 and b.take("gus", 4, now=t) == 0
    just_after = 660.0 + 1  # a fixed window would allow 4 more here
    wait = a.take("ana", 4, now=just_after)
    assert wait > 0
    assert a.take("ana", 4, now=just_after + wait + 0.01) == 0  # the promised time is right
    assert a.take("ana", 4, now=just_after + 180) == 0


def test_shared_cooldown_keeps_the_latest_deadline(mdb):
    a, b = MongoState(), MongoState()
    a.set_cooldown("model", 100.0)
    b.set_cooldown("model", 50.0)
    assert a.cooldown_until("model") == b.cooldown_until("model") == 100.0 and a.cooldown_until("other") == 0
