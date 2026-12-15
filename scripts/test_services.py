"""The production layout on one machine: API and worker in separate containers, Google's Pub/Sub emulator between them,
a real MongoDB with Atlas Search behind them. Only the models are offline.

    docker build -t verity:local . && python scripts/test_services.py verity:local

Checks that a job travels API -> Pub/Sub -> worker, that neither service answers the other's routes, and that a job
survives its worker being killed: the lease runs out, Pub/Sub delivers again, a new worker finishes it.
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

NET = "verity-services"
DB, QUEUE, API, WORKER = (f"{NET}-{n}" for n in ("db", "queue", "api", "worker"))
PORT, KEY = 18081, "services-test"
TOPIC, SUBSCRIPTION = "projects/local/topics/jobs", "projects/local/subscriptions/worker"
EMULATOR = "gcr.io/google.com/cloudsdktool/google-cloud-cli:emulators"
REPO = Path(__file__).resolve().parents[1]

CONFIG = {"MONGODB_URI": f"mongodb://{DB}:27017/?directConnection=true", "LLM_PROVIDER": "fake",
          "EMBEDDING_PROVIDER": "hash", "EMBEDDING_DIM": "256", "ALLOW_SEARCH_FALLBACK": "0", "SHARED_STATE": "mongo",
          "QUEUE_BACKEND": "pubsub", "PUBSUB_TOPIC": TOPIC, "PUBSUB_EMULATOR_HOST": f"{QUEUE}:8085",
          "STAGING_URI": "/staging", "REQUEST_DEADLINE_S": "20", "WEB_CONCURRENCY": "1"}


def docker(*args: str, check: bool = True) -> str:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"})
    if check and r.returncode:
        sys.exit(f"docker {' '.join(args[:4])} ...: {r.stderr[-800:]}")
    return r.stdout.strip()


def call(method: str, path: str, body=None, base: str = f"http://127.0.0.1:{PORT}") -> tuple[int, dict]:
    req = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-API-Key": KEY})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def until(check, what: str, seconds: float):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            value = check()
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            value = None
        if value:
            return value
        time.sleep(0.5)
    logs = "\n".join(f"--- {n}\n{docker('logs', '--tail', '15', n, check=False)}" for n in (API, WORKER, QUEUE))
    sys.exit(f"timeout: {what}\n{logs}")


def cleanup() -> None:
    docker("rm", "-f", API, WORKER, QUEUE, DB, check=False)
    docker("network", "rm", NET, check=False)
    docker("volume", "rm", NET, check=False)


def service(image: str, name: str, role: str, **extra: str) -> None:
    env = [x for k, v in {**CONFIG, "VERITY_ROLE": role, **extra}.items() for x in ("-e", f"{k}={v}")]
    ports = ["-p", f"127.0.0.1:{PORT}:8080"] if role == "api" else []
    docker("run", "-d", "--name", name, "--network", NET, "-v", f"{NET}:/staging", "--read-only", "--tmpfs", "/tmp",
           *ports, *env, image)


def exec_in_worker(code: str) -> str:
    return docker("exec", WORKER, "python", "-c", code)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    image = ap.parse_args().image
    cleanup()
    try:
        print("== database, search indexes, queue", flush=True)
        docker("network", "create", NET)
        docker("volume", "create", NET)
        docker("run", "--rm", "-u", "0", "-v", f"{NET}:/staging", image, "chown", "10001", "/staging")
        docker("run", "-d", "--name", DB, "--network", NET, "--memory", "1500m", "mongodb/mongodb-atlas-local:8.0")
        docker("run", "-d", "--name", QUEUE, "--network", NET, "-p", "127.0.0.1:18085:8085", "--memory", "600m", EMULATOR,
               "gcloud", "beta", "emulators", "pubsub", "start", "--project=local", "--host-port=0.0.0.0:8085")
        until(lambda: docker("inspect", "-f", "{{.State.Health.Status}}", DB) == "healthy", "database", 120)
        env = [x for k, v in CONFIG.items() for x in ("-e", f"{k}={v}")]
        print(docker("run", "--rm", "--network", NET, *env, image, "python", "-m", "scripts.setup_db").split("\n")[-1])
        emulator = "http://127.0.0.1:18085/v1/"
        until(lambda: call("PUT", TOPIC, {}, emulator)[0] in (200, 409), "Pub/Sub emulator", 120)
        call("PUT", SUBSCRIPTION, {"topic": TOPIC, "ackDeadlineSeconds": 60,
                                   "pushConfig": {"pushEndpoint": f"http://{WORKER}:8080/tasks/jobs"},
                                   "retryPolicy": {"minimumBackoff": "1s", "maximumBackoff": "5s"}}, emulator)

        print("== separate services", flush=True)
        service(image, API, "api", VERITY_API_KEY=KEY)
        service(image, WORKER, "worker", FAKE_LLM_LATENCY_MS="200")
        until(lambda: call("GET", "/readyz")[1].get("ready"), "API", 60)
        assert call("POST", "/tasks/jobs", {})[0] == 404, "the API must not serve internal routes"
        status = exec_in_worker("import urllib.request as u, urllib.error as e\n"
                                "try: print(u.urlopen('http://127.0.0.1:8080/engagements').status)\n"
                                "except e.HTTPError as x: print(x.code)")
        assert status == "404", "the worker must not serve user routes"
        subprocess.run([sys.executable, str(REPO / "scripts" / "smoke_test.py"), "--url", f"http://127.0.0.1:{PORT}"],
                       check=True, env={**os.environ, "VERITY_KEY": KEY})

        print("== worker killed in the middle of a job", flush=True)
        docker("rm", "-f", WORKER)
        service(image, WORKER, "worker", FAKE_LLM_LATENCY_MS="3000")
        question = {"engagement_id": "crash-test", "question": "Does this job survive its worker?"}
        links = call("POST", "/jobs/ask", question)[1]
        job = lambda: call("GET", links["status_url"])[1]  # noqa: E731
        until(lambda: job().get("status") == "running" and len(job()["events"]) >= 3, "job to be half-way", 60)
        docker("kill", WORKER)
        print(f"killed while in step '{job()['events'][-1]['step']}'", flush=True)
        docker("rm", "-f", WORKER)
        service(image, WORKER, "worker")
        t0 = time.monotonic()
        done = until(lambda: job() if job().get("status") in ("succeeded", "failed") else None, "takeover", 150)
        assert done["status"] == "succeeded" and done["attempts"] == 2, (done["status"], done["attempts"], done["error"])
        print(f"a new worker finished it on attempt {done['attempts']}, {time.monotonic() - t0:.0f} s after the crash "
              f"(lease: {int(CONFIG['REQUEST_DEADLINE_S']) + 30} s)")
        print("services test passed")
    finally:
        cleanup()


if __name__ == "__main__":
    main()
