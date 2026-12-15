"""Latency of the agent graph with and without parallel research, at a simulated model latency.

    python -m scripts.bench_agent [--latency-ms 800] [--runs 5]

Runs offline: every model call sleeps for a fixed time instead of calling a provider. That isolates what the code
controls (how many calls wait for each other) from what it does not (provider speed, rate limits), costs nothing and
gives the same result every time. It says nothing about the absolute latency with a real model.
"""
from __future__ import annotations

import argparse
import logging
import os
import statistics

os.environ.update({"MONGODB_URI": "mongomock://", "LLM_PROVIDER": "fake", "EMBEDDING_PROVIDER": "hash",
                   "EMBEDDING_DIM": "256", "EMBEDDING_CACHE": "off", "CHECKPOINTER": "memory", "ENV": "test"})

from verity.agents import nodes  # noqa: E402
from verity.config import settings  # noqa: E402
from verity.ingest.pipeline import ingest_path  # noqa: E402
from verity.service import ask  # noqa: E402

ENG = "acme-payments"
SUB_QUESTIONS = ["What caused the ERR-4471 timeouts on PAY-API?", "Can the platform survive a regional outage?",
                 "Which secrets or access findings are open?", "How is the ledger failover tested?"]


def supervisor_with(n: int):
    """The offline supervisor plans one sub-question; real ones plan up to MAX_SUBQUESTIONS."""
    real = nodes.generate

    def generate(task, *args, **kw):
        if task == "plan":
            kw["fallback"] = lambda: {"out_of_scope": False, "subquestions": [
                {"question": q, "specialist": "general", "kinds": [], "use_records": False} for q in SUB_QUESTIONS[:n]]}
        return real(task, *args, **kw)
    return generate


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--latency-ms", type=int, default=800)
    ap.add_argument("--runs", type=int, default=5)
    a = ap.parse_args()
    logging.disable(logging.CRITICAL)
    ingest_path("data/sample", ENG)
    settings.fake_llm_latency_ms = a.latency_ms
    real = nodes.generate
    print(f"simulated model latency {a.latency_ms} ms, median of {a.runs} runs\n")
    print("| sub-questions | model calls | sequential | parallel | speed-up |\n|---|---|---|---|---|")
    for n in (1, 2, 4):
        nodes.generate = supervisor_with(n)
        took = {}
        for workers in (1, 4):
            settings.research_parallelism = workers
            runs = [ask("What are the top reliability risks?", ENG, use_cache=False) for _ in range(a.runs)]
            took[workers] = statistics.median(r["metrics"]["latency_ms"] for r in runs) / 1000
        nodes.generate = real
        print(f"| {n} | {runs[0]['metrics']['llm_calls']} | {took[1]:.1f} s | {took[4]:.1f} s | {took[1] / took[4]:.1f}x |")


if __name__ == "__main__":
    main()
