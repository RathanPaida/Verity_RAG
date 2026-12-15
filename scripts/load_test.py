"""Concurrent load test against a running API: throughput, latency percentiles, errors, cost per request.

    python -m scripts.load_test --url http://localhost:8000 --mode search --concurrency 16 --requests 200
    python -m scripts.load_test --mode ask  [--no-cache]      synchronous agent runs
    python -m scripts.load_test --mode jobs [--no-cache]      background agent runs: submit, then poll to the end
"""
import argparse
import json
import random
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from eval.run_eval import load_golden


class Client:
    def __init__(self, url: str, key: str, engagement: str, use_cache: bool):
        self.url, self.key, self.engagement, self.use_cache = url.rstrip("/"), key, engagement, use_cache

    def http(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-API-Key": self.key})
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read())

    def search(self, question: str) -> dict:
        self.http("POST", "/search", {"engagement_id": self.engagement, "query": question[:500]})
        return {}

    def ask(self, question: str) -> dict:
        r = self.http("POST", "/ask", {"engagement_id": self.engagement, "question": question,
                                       "use_cache": self.use_cache})
        return {"cost_usd": r["metrics"]["cost_usd"], "cache_hit": r["cache"]["hit"]}

    def jobs(self, question: str) -> dict:
        t0 = time.perf_counter()
        links = self.http("POST", "/jobs/ask", {"engagement_id": self.engagement, "question": question,
                                                "use_cache": self.use_cache})
        submitted = (time.perf_counter() - t0) * 1000
        while (job := self.http("GET", links["status_url"]))["status"] not in ("succeeded", "failed"):
            time.sleep(0.1)
        if job["status"] == "failed":
            raise RuntimeError(job["error"])
        return {"submit_ms": submitted, "cost_usd": job["result"]["metrics"]["cost_usd"],
                "cache_hit": job["result"]["cache"]["hit"]}

    def measure(self, mode: str, question: str) -> dict:
        t0 = time.perf_counter()
        try:
            extra = getattr(self, mode)(question)
        except (urllib.error.URLError, RuntimeError, OSError) as e:
            return {"ok": False, "ms": (time.perf_counter() - t0) * 1000, "error": str(e)}
        return {"ok": True, "ms": (time.perf_counter() - t0) * 1000, **extra}


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p / 100 * len(xs)))] if xs else float("nan")


def run(client: Client, mode: str, concurrency: int, requests: int, seed: int = 1) -> dict:
    rnd = random.Random(seed)
    questions = [rnd.choice(load_golden())["question"] for _ in range(requests)]
    t0 = time.perf_counter()
    with ThreadPoolExecutor(concurrency) as pool:
        res = list(pool.map(lambda q: client.measure(mode, q), questions))
    wall = time.perf_counter() - t0
    ok = [r for r in res if r["ok"]]
    ms = [r["ms"] for r in ok]
    out = {"mode": mode, "concurrency": concurrency, "requests": requests, "errors": len(res) - len(ok),
           "per_second": round(len(ok) / wall, 1), "p50_ms": round(pct(ms, 50)), "p95_ms": round(pct(ms, 95)),
           "max_ms": round(max(ms, default=0))}
    if ok and "cost_usd" in ok[0]:
        out["cost_per_request_usd"] = round(sum(r["cost_usd"] for r in ok) / len(ok), 5)
        out["cache_hit_rate"] = round(sum(r["cache_hit"] for r in ok) / len(ok), 2)
    if ok and "submit_ms" in ok[0]:
        out["submit_p95_ms"] = round(pct([r["submit_ms"] for r in ok], 95))
    out["error_samples"] = sorted({r["error"] for r in res if not r["ok"]})[:3]
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--key", default="")
    ap.add_argument("--engagement", default="acme-payments")
    ap.add_argument("--mode", choices=["search", "ask", "jobs"], default="ask")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--requests", type=int, default=20)
    ap.add_argument("--no-cache", action="store_true")
    a = ap.parse_args()
    r = run(Client(a.url, a.key, a.engagement, not a.no_cache), a.mode, a.concurrency, a.requests)
    for k, v in r.items():
        print(f"{k:22} {v}")


if __name__ == "__main__":
    main()
