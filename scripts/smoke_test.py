"""End-to-end check of a deployment: upload a document, ask about it, expect a cited answer, purge it all again.

    VERITY_KEY=<admin api key> python scripts/smoke_test.py --url https://...

Uses only the standard library, so it runs on a bare CI machine. GOOGLE_ID_TOKEN is sent as well when the Cloud Run
service is private.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

DOC = """---
title: Smoke Test Runbook
kind: runbook
---
# Failover

The checkout database fails over to the replica in Zurich within 45 seconds. The on-call engineer confirms it.
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--timeout", type=float, default=240)
    a = ap.parse_args()
    engagement = f"smoke-{uuid.uuid4().hex[:8]}"
    base = {"X-API-Key": os.getenv("VERITY_KEY", "")}
    if os.getenv("GOOGLE_ID_TOKEN"):
        base["Authorization"] = f"Bearer {os.environ['GOOGLE_ID_TOKEN']}"

    def call(method, path, body=None, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(a.url.rstrip("/") + path, method=method, data=data,
                                     headers={**base, **({"Content-Type": content_type} if data else {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            sys.exit(f"{method} {path} -> {e.code}: {e.read()[:500].decode(errors='replace')}")

    def finish(links):
        end = time.monotonic() + a.timeout
        while time.monotonic() < end:
            job = call("GET", links["status_url"])
            if job["status"] == "failed":
                sys.exit(f"{links['kind']} job failed: {job['error']}")
            if job["status"] == "succeeded":
                return job["result"]
            time.sleep(1)
        sys.exit(f"{links['kind']} job still {job['status']} after {a.timeout:.0f} s: is the worker receiving messages?")

    print("version", call("GET", "/version"))
    boundary = uuid.uuid4().hex
    form = (f'--{boundary}\r\nContent-Disposition: form-data; name="engagement_id"\r\n\r\n{engagement}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="runbook.md"\r\n'
            f"Content-Type: text/markdown\r\n\r\n{DOC}\r\n--{boundary}--\r\n").encode()
    try:
        done = finish(call("POST", "/ingest", form, f"multipart/form-data; boundary={boundary}"))
        assert done["results"][0]["status"] == "created", done
        end = time.monotonic() + 60
        while not call("POST", "/search", {"engagement_id": engagement, "query": "checkout database failover"}):
            if time.monotonic() > end:
                sys.exit("the uploaded document never became searchable")
            time.sleep(1)  # search indexes are eventually consistent
        question = {"engagement_id": engagement, "question": "How fast does the checkout database fail over, and where to?"}
        result = finish(call("POST", "/jobs/ask", question))
        assert result["status"] == "answered" and result["citations"], result["status"]
        assert "45" in result["answer"], result["answer"]
        print(f"answered in {result['metrics']['latency_ms'] / 1000:.1f} s with {len(result['citations'])} citation(s)")
    finally:
        finish(call("DELETE", f"/engagements/{engagement}?confirm={engagement}"))
    print("smoke test passed")


if __name__ == "__main__":
    main()
