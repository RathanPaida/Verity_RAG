"""deploy/rollout.sh against a fake gcloud: the canary must finish when healthy and go back by itself when not."""
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "rollout.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("jq"), reason="needs bash and jq")

GCLOUD = '''#!/usr/bin/env python3
"""Keeps traffic per service in $STATE and answers log queries from $ERRORS, $REQUESTS and $CRASHES."""
import json, os, re, sys
args = sys.argv[1:]
state = json.load(open(os.environ["STATE"]))
if args[:3] == ["run", "services", "describe"]:
    s = args[3]
    traffic = [{"revisionName": r, "percent": p} for r, p in state[s].items()]
    print(json.dumps({"status": {"traffic": traffic + [{"revisionName": s + "-new", "tag": "candidate"}]}}))
elif args[:3] == ["run", "services", "update-traffic"]:
    s, split = args[3], args[args.index("--to-revisions") + 1]
    state[s] = {r: int(p) for r, p in (x.split("=") for x in split.split(","))}
    state.setdefault("history", []).append([s, state[s]])
    json.dump(state, open(os.environ["STATE"], "w"))
elif args[:2] == ["logging", "read"]:
    q = args[2]
    service = re.search(r'revision_name="(verity-\\\\w+)-new"', q).group(1)
    counts = json.loads(os.environ["COUNTS"]).get(service, {})
    kind = "crashes" if "textPayload" in q else "requests" if "status>0" in q else "errors"
    print("\\\\n".join(f"id{i}" for i in range(counts.get(kind, 0))))
else:
    sys.exit(f"unexpected call: {args}")
'''.replace("\\\\", "\\")


@pytest.fixture()
def rollout(tmp_path):
    gcloud = tmp_path / "bin" / "gcloud"
    gcloud.parent.mkdir()
    gcloud.write_text(GCLOUD)
    gcloud.chmod(gcloud.stat().st_mode | stat.S_IEXEC)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({s: {f"{s}-old": 100} for s in ("verity-api", "verity-worker")}))

    def run(*steps, **counts):
        env = {**os.environ, "PATH": f"{gcloud.parent}:{os.environ['PATH']}", "STATE": str(state), "PROJECT": "p",
               "REGION": "r", "SOAK_S": "0", "COUNTS": json.dumps({f"verity-{k}": v for k, v in counts.items()})}
        r = subprocess.run(["bash", str(SCRIPT), *steps], env=env, capture_output=True, text=True, timeout=60)
        return r, json.loads(state.read_text())
    return run


HEALTHY = {"requests": 200, "errors": 1}


def test_healthy_canary_reaches_full_traffic_in_steps(rollout):
    r, state = rollout("10", "50", "100", api=HEALTHY, worker=HEALTHY)
    assert r.returncode == 0, r.stderr
    api = [split for service, split in state["history"] if service == "verity-api"]
    assert api == [{"verity-api-new": 10, "verity-api-old": 90}, {"verity-api-new": 50, "verity-api-old": 50},
                   {"verity-api-new": 100}]


@pytest.mark.parametrize("counts", [
    {"api": {"requests": 200, "errors": 10}, "worker": HEALTHY},  # 5% errors
    {"api": HEALTHY, "worker": {"requests": 50, "errors": 0, "crashes": 1}},
    {"api": {"requests": 0, "errors": 3}, "worker": HEALTHY},
])
def test_unhealthy_canary_rolls_both_services_back(rollout, counts):
    r, state = rollout("10", "50", "100", **counts)
    assert r.returncode == 1 and "rolling back" in r.stdout
    assert state["verity-api"] == {"verity-api-old": 100} and state["verity-worker"] == {"verity-worker-old": 100}
    assert not any(max(split.values()) == 50 for _, split in state["history"])  # stopped at the first step


def test_quiet_service_is_not_an_error(rollout):
    r, state = rollout("10", "100")
    assert r.returncode == 0 and state["verity-api"] == {"verity-api-new": 100}


def test_all_at_once_skips_the_soak(rollout):
    r, state = rollout("100")
    assert r.returncode == 0 and state["verity-worker"] == {"verity-worker-new": 100}
