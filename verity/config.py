"""Central settings (env / .env). In Cloud Run, secrets come from Secret Manager as env vars."""
import os
import re

from dotenv import load_dotenv

load_dotenv()


def _f(name, default):
    return float(os.getenv(name, default))


def _i(name, default):
    return int(os.getenv(name, default))


def _b(name, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None or v == "" else v.strip().lower() in ("1", "true", "yes", "on")


def _list(name, default: str = "") -> list[str]:
    return [x.strip() for x in os.getenv(name, default).split(",") if x.strip()]


_ENV = os.getenv("ENV", "development")
_PROD = _ENV == "production"


class Settings:
    # MongoDB
    mongodb_uri = os.getenv("MONGODB_URI", "mongodb://localhost:27017/?directConnection=true")
    mongodb_db = os.getenv("MONGODB_DB", "verity")
    vector_index = "chunks_vector"
    text_index = "chunks_text"

    # Google Cloud / Vertex AI
    gcp_project = os.getenv("GOOGLE_CLOUD_PROJECT", "")
    gcp_location = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")

    # LLM gateway: gemini | claude (Vertex AI) | bedrock (Claude on AWS) | fake
    llm_provider = os.getenv("LLM_PROVIDER", "gemini")
    model_fast = os.getenv("MODEL_FAST", "gemini-3.8-flash")   # supervisor / researcher / verifier
    model_strong = os.getenv("MODEL_STRONG", "gemini-3.1-pro-preview")  # analyst / writer
    claude_model = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
    claude_region = os.getenv("CLAUDE_VERTEX_REGION", "global")  # global | us | eu; Claude 4.7+ has no single regions
    claude_effort = os.getenv("MODEL_EFFORT", "medium")  # low | medium | high | xhigh | max
    # Ordered fallbacks used on 429 / 5xx (quota exhausted, model overloaded); comma-separated
    model_fallbacks = [m.strip() for m in os.getenv(
        "MODEL_FALLBACKS", "gemini-3-flash-preview,gemini-3.5-flash-lite").split(",") if m.strip()]
    llm_retry_attempts = _i("LLM_RETRY_ATTEMPTS", 3)      # per model, before falling back
    llm_timeout_ms = _i("LLM_TIMEOUT_MS", 120_000)  # analyst and writer: long outputs
    llm_fast_timeout_ms = _i("LLM_FAST_TIMEOUT_MS", 45_000)  # short agent steps; a model that hangs is replaced
    fast_thinking_level = os.getenv("FAST_THINKING_LEVEL", "low")  # minimal | low | medium | high (Gemini 3)
    fake_llm_latency_ms = _i("FAKE_LLM_LATENCY_MS", 0)  # offline benchmarks: simulated model latency per call

    # AWS (optional: LLM_PROVIDER=bedrock, s3:// ingestion). Install the `aws` extra.
    aws_region = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1"))
    bedrock_model = os.getenv("BEDROCK_MODEL", "anthropic.claude-opus-5-5")  # Bedrock IDs take an anthropic. prefix

    # Embeddings: vertex | hash
    embedding_provider = os.getenv("EMBEDDING_PROVIDER", "gemini")  # gemini | vertex (alias) | hash
    embedding_model = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
    embedding_dim = _i("EMBEDDING_DIM", 768)
    # Content-addressed embedding cache: mongo (shared by every instance) | sqlite (one machine) | off.
    # Never use sqlite on Cloud Run: its disk is RAM, so the file grows until the instance is killed.
    embedding_cache_path = os.getenv("EMBEDDING_CACHE_PATH", ".cache/embeddings.sqlite")
    embedding_cache = os.getenv("EMBEDDING_CACHE", "") or ("sqlite" if embedding_cache_path else "off")
    embedding_cache_ttl_days = _i("EMBEDDING_CACHE_TTL_DAYS", 90)

    # Chunking
    chunk_tokens = _i("CHUNK_TOKENS", 350)

    # Retrieval
    top_k = _i("TOP_K", 8)
    rrf_k = _i("RRF_K", 60)
    vector_weight = _f("VECTOR_WEIGHT", 1.0)
    text_weight = _f("TEXT_WEIGHT", 1.0)
    min_evidence_score = _f("MIN_EVIDENCE_SCORE", 0.02)  # fused RRF score below this = weak evidence
    # Local indexes (verity/index) serve retrieval when Atlas Search is unavailable. Production must not do that
    # silently: there a missing search index is an outage (503 + alert), not a slow full scan.
    allow_search_fallback = _b("ALLOW_SEARCH_FALLBACK", not _PROD)
    # Exact scan below this size, HNSW above it. Measured (docs/INDEXING.md): at 100k chunks the scan takes 3 ms, and
    # building the graph takes minutes, so it only pays off for large corpora that rarely change.
    ann_min_chunks = _i("ANN_MIN_CHUNKS", 200_000)

    # Agent budgets
    max_react_steps = _i("MAX_REACT_STEPS", 4)
    max_verify_retries = _i("MAX_VERIFY_RETRIES", 1)
    max_subquestions = _i("MAX_SUBQUESTIONS", 4)
    research_parallelism = _i("RESEARCH_PARALLELISM", 4)  # sub-questions researched concurrently; 1 = sequential
    max_citations_per_claim = _i("MAX_CITATIONS_PER_CLAIM", 2)
    # Out-of-scope verdicts are overridden when the sources cover at least this share of the question's terms
    scope_override_coverage = _f("SCOPE_OVERRIDE_COVERAGE", 0.6)
    request_deadline_s = _f("REQUEST_DEADLINE_S", 240)  # must stay below the platform timeout (Cloud Run: 300 s)
    checkpointer = os.getenv("CHECKPOINTER", "mongodb")  # mongodb | memory

    # Semantic answer cache (cost-per-request optimisation); 0 disables
    cache_ttl_hours = _f("CACHE_TTL_HOURS", 24)
    cache_min_similarity = _f("CACHE_MIN_SIMILARITY", 0.97)

    # Demo: ingest data/sample at startup when the DB is empty (handy with mongomock://)
    auto_ingest_sample = os.getenv("AUTO_INGEST_SAMPLE", "0") == "1"
    demo_engagement = os.getenv("DEMO_ENGAGEMENT", "acme-payments")

    # Security: who is calling (verity/auth.py). Any combination may be enabled; none = open (local dev only).
    iap_audience = os.getenv("IAP_AUDIENCE", "")  # /projects/<number>/global/backendServices/<id>
    admin_users = _list("ADMIN_USERS")  # emails (IAP) with access to every engagement
    # JSON list of {"sha256": "<hex>", "user": "...", "role": "analyst|admin", "engagements": ["..."] | ["*"]}
    api_keys_json = os.getenv("VERITY_API_KEYS", "")
    api_key = os.getenv("VERITY_API_KEY", "")  # single admin key (bootstrap / break-glass)
    # requests per minute per caller on expensive routes; 0 disables
    rate_limit_per_minute = _i("RATE_LIMIT_PER_MINUTE", 30)
    cors_origins = _list("CORS_ORIGINS")
    max_upload_mb = _i("MAX_UPLOAD_MB", 20)
    max_upload_files = _i("MAX_UPLOAD_FILES", 50)
    max_pdf_pages = _i("MAX_PDF_PAGES", 500)

    # Runtime
    env = _ENV  # development | test | production
    role = os.getenv("VERITY_ROLE", "all")  # api (user-facing) | worker (jobs, events) | all (one process, dev)
    # Counters every instance must agree on (rate limits, model cooldowns): mongo | memory (one process)
    shared_state = os.getenv("SHARED_STATE", "mongo" if _PROD else "memory")
    # Background jobs: pubsub (push to the worker service) | inline (thread pool in this process)
    queue_backend = os.getenv("QUEUE_BACKEND", "pubsub" if _PROD else "inline")
    pubsub_topic = os.getenv("PUBSUB_TOPIC", "")  # projects/<p>/topics/<t>
    worker_invokers = _list("WORKER_INVOKERS")  # service accounts allowed to call worker routes
    staging_uri = os.getenv("STAGING_URI", ".cache/staging")  # uploads wait here for the worker: dir | gs:// | s3://
    raw_sources_uri = os.getenv("RAW_SOURCES_URI", "")  # bucket with <engagement_id>/<file>; emptied by a purge
    job_max_attempts = _i("JOB_MAX_ATTEMPTS", 3)
    job_timeout_s = _f("JOB_TIMEOUT_S", 540)  # ingestion and purge; below the 600 s Pub/Sub ack deadline
    enable_eval_api = _b("ENABLE_EVAL_API", not _PROD)  # golden-set runs take ~30 min: use the verity-eval job
    log_level = os.getenv("LOG_LEVEL", "INFO")
    log_format = os.getenv("LOG_FORMAT", "json" if os.getenv("K_SERVICE") else "text")  # K_SERVICE = Cloud Run
    build_sha = os.getenv("BUILD_SHA", "dev")
    # Gemini backend: auto (Vertex AI when GOOGLE_CLOUD_PROJECT is set) | vertex | api (GEMINI_API_KEY)
    gemini_backend = os.getenv("GEMINI_BACKEND", "auto")
    mongo_timeout_ms = _i("MONGO_TIMEOUT_MS", 5000)
    mongo_max_pool = _i("MONGO_MAX_POOL", 50)

    def problems(self) -> list[str]:
        """Configuration errors that must stop a production deployment (checked at startup)."""
        out: list[str] = []
        if self.llm_provider not in ("gemini", "claude", "bedrock", "fake"):
            out.append(f"LLM_PROVIDER={self.llm_provider!r} is not one of gemini|claude|bedrock|fake")
        if self.embedding_provider not in ("gemini", "vertex", "hash"):
            out.append(f"EMBEDDING_PROVIDER={self.embedding_provider!r} is not one of gemini|vertex|hash")
        if self.gemini_backend not in ("auto", "vertex", "api"):
            out.append(f"GEMINI_BACKEND={self.gemini_backend!r} is not one of auto|vertex|api")
        if self.gemini_backend == "vertex" and not self.gcp_project:
            out.append("GEMINI_BACKEND=vertex needs GOOGLE_CLOUD_PROJECT")
        if self.checkpointer not in ("mongodb", "memory"):
            out.append(f"CHECKPOINTER={self.checkpointer!r} is not one of mongodb|memory")
        for name, value, allowed in (("VERITY_ROLE", self.role, ("api", "worker", "all")),
                                     ("SHARED_STATE", self.shared_state, ("mongo", "memory")),
                                     ("QUEUE_BACKEND", self.queue_backend, ("pubsub", "inline")),
                                     ("EMBEDDING_CACHE", self.embedding_cache, ("mongo", "sqlite", "off"))):
            if value not in allowed:
                out.append(f"{name}={value!r} is not one of {'|'.join(allowed)}")
        if self.queue_backend == "pubsub" and not self.pubsub_topic and self.role != "worker":
            out.append("QUEUE_BACKEND=pubsub needs PUBSUB_TOPIC")
        out += self._auth_problems()
        if self.env == "production":
            if not (self.iap_audience or self.api_keys_json or self.api_key) and self.role != "worker":
                out.append("authentication is not configured: set IAP_AUDIENCE, VERITY_API_KEYS or VERITY_API_KEY")
            if self.role == "all":
                out.append("VERITY_ROLE=all mixes public and internal routes; deploy api and worker separately")
            if self.role == "worker" and not self.worker_invokers:
                out.append("WORKER_INVOKERS must list the service accounts allowed to call the worker")
            if self.shared_state != "mongo":
                out.append("SHARED_STATE=memory gives every instance its own rate limits and model cooldowns")
            if self.queue_backend != "pubsub":
                out.append("QUEUE_BACKEND=inline loses queued work when an instance stops")
            if self.embedding_cache == "sqlite":
                out.append("EMBEDDING_CACHE=sqlite grows in instance memory on Cloud Run; use mongo or off")
            if self.allow_search_fallback:
                out.append("ALLOW_SEARCH_FALLBACK=1 would hide missing search indexes behind full scans")
            if self.mongodb_uri.startswith("mongomock://"):
                out.append("MONGODB_URI=mongomock:// is not allowed in production")
            if self.llm_provider == "fake" or self.embedding_provider == "hash":
                out.append("offline providers (fake LLM / hash embeddings) are not allowed in production")
        return out

    def _auth_problems(self) -> list[str]:
        if not self.api_keys_json:
            return []
        import json

        try:
            entries = json.loads(self.api_keys_json)
        except json.JSONDecodeError:
            return ["VERITY_API_KEYS is not valid JSON"]
        out = []
        for i, e in enumerate(entries if isinstance(entries, list) else [None]):
            if not isinstance(e, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(e.get("sha256", ""))) \
                    or not e.get("user") or not isinstance(e.get("engagements"), list):
                out.append(f"VERITY_API_KEYS[{i}] needs sha256 (64 hex), user and engagements")
        return out

    def summary(self) -> dict:
        """Non-secret view of the effective configuration (logged at startup, served by /version)."""
        return {"env": self.env, "build": self.build_sha, "llm": self.llm_provider, "model_fast": self.model_fast,
                "model_strong": self.model_strong, "fallbacks": self.model_fallbacks,
                "embeddings": f"{self.embedding_provider}:{self.embedding_model}/{self.embedding_dim}",
                "gemini_backend": self.gemini_backend, "checkpointer": self.checkpointer,
                "role": self.role, "queue": self.queue_backend, "shared_state": self.shared_state,
                "embedding_cache": self.embedding_cache, "search_fallback": self.allow_search_fallback,
                "auth": self.auth_enabled(), "rate_limit_per_minute": self.rate_limit_per_minute}

    def auth_enabled(self) -> bool:
        return bool(self.iap_audience or self.api_keys_json or self.api_key)


settings = Settings()

# USD per 1M tokens (input, output), standard paid tier, prompts <= 200k tokens.
# Source: Gemini API pricing page, checked 2026-11-20. gemini-3.8-flash rates apply through 2026-12-31
# ($1.50 / $7.50 from 2027-01-01). Re-check before quoting costs; override with PRICE_<MODEL>="in,out".
PRICES = {
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.75, 3.75),
    "gemini-3-flash-preview": (0.50, 3.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.1-pro-preview": (2.00, 12.00),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-embedding-001": (0.15, 0.0),
    "claude-opus-5-5": (4.00, 20.00),
    "anthropic.claude-opus-5-5": (4.00, 20.00),  # Anthropic list price; check the Bedrock pricing page for yours
    "fake": (0.0, 0.0),
}
for _k, _v in os.environ.items():
    if _k.startswith("PRICE_"):
        _i_, _o_ = (float(x) for x in _v.split(","))
        PRICES[_k[6:].lower().replace("_", "-")] = (_i_, _o_)


def check() -> None:
    """`python -m verity.config`: the container runs this before the server. With several worker processes uvicorn
    exits with status 0 even when none of them could start, which looks like success to whatever started it."""
    problems = settings.problems()
    if problems and settings.env == "production":
        raise SystemExit("refusing to start with invalid production configuration:\n  " + "\n  ".join(problems))


if __name__ == "__main__":
    check()
