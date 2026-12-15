"""Who may do what: identity, per-engagement access, tenant isolation of every by-ID path, redaction, purge."""
import base64
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import wait_for_job
from verity import auth, db
from verity.api import main
from verity.config import settings
from verity.memory import store as memory
from verity.repositories import Repositories

ACME, GLOBEX = "acme-payments", "globex-logistics"


def key_entry(key: str, user: str, engagements: list[str], role: str = "analyst") -> dict:
    return {"sha256": hashlib.sha256(key.encode()).hexdigest(), "user": user, "role": role, "engagements": engagements}


@pytest.fixture()
def client(two_tenants, monkeypatch):
    monkeypatch.setattr(settings, "api_keys_json", json.dumps([
        key_entry("acme-key", "ana", [ACME]), key_entry("globex-key", "gus", [GLOBEX]),
        key_entry("root-key", "root", ["*"], role="admin")]))
    with TestClient(main.app) as c:
        yield c


def key(name: str) -> dict:
    return {"X-API-Key": f"{name}-key"}


# ----------------------------------------------------------------------------- access per engagement

def test_unknown_callers_are_rejected(client):
    assert client.get("/engagements").status_code == 401
    assert client.get("/engagements", headers={"X-API-Key": "guess"}).status_code == 401


def test_callers_see_only_their_engagements(client):
    assert client.get("/engagements", headers=key("acme")).json() == [ACME]
    assert client.get("/engagements", headers=key("root")).json() == [ACME, GLOBEX]
    assert client.get("/me", headers=key("acme")).json() == {"user": "ana", "admin": False, "engagements": [ACME]}


def test_every_route_refuses_another_clients_data(client):
    """Same answer as for something that does not exist, so not even a client's name leaks."""
    q = {"engagement_id": GLOBEX}
    chunk = db.chunks().find_one({"engagement_id": GLOBEX})
    mem = memory.remember(GLOBEX, "gus", "decision", "Globex keeps the old warehouse system")
    db.runs().insert_one({"_id": "run-g", "engagement_id": GLOBEX, "totals": {}})
    db.jobs().insert_one({"_id": "job-g", "engagement_id": GLOBEX, "kind": "ask", "status": "succeeded", "events": []})
    calls = [("GET", f"/sources/{chunk['source_id']}", {}), ("GET", f"/chunks/{chunk['_id']}", {}),
             ("GET", "/runs/run-g", {"params": q}), ("GET", "/jobs/job-g", {"params": q}),
             ("GET", "/jobs/job-g/events", {"params": q}), ("DELETE", f"/memories/{mem['id']}", {"params": q}),
             ("GET", "/sources", {"params": q}), ("GET", "/runs", {"params": q}), ("GET", "/jobs", {"params": q}),
             ("GET", "/memories", {"params": q}), ("GET", "/metrics", {"params": q}),
             ("GET", "/eval/history", {"params": q}), ("GET", f"/engagements/{GLOBEX}/members", {}),
             ("GET", f"/engagements/{GLOBEX}/audit", {}),
             ("POST", "/search", {"json": {**q, "query": "audit"}}),
             ("POST", "/ask", {"json": {**q, "question": "What was audited?"}}),
             ("POST", "/jobs/ask", {"json": {**q, "question": "What was audited?"}}),
             ("POST", "/feedback", {"json": {**q, "type": "decision", "content": "planted"}}),
             ("POST", "/ingest", {"data": q, "files": [("files", ("a.md", b"# planted", "text/markdown"))]})]
    for method, path, kw in calls:
        r = client.request(method, path, headers=key("acme"), **kw)
        assert r.status_code == 404, f"{method} {path} -> {r.status_code}"
    assert client.get("/runs/run-g", params=q, headers=key("globex")).status_code == 200


def test_ids_of_another_client_do_not_work_inside_the_callers_engagement(client):
    """The access check passes for the caller's own engagement; the repository filter must still say no."""
    db.runs().insert_one({"_id": "run-g", "engagement_id": GLOBEX, "totals": {}})
    foreign = memory.remember(GLOBEX, "gus", "decision", "Globex keeps the old warehouse system")["id"]
    q = {"engagement_id": ACME}
    assert client.get("/runs/run-g", params=q, headers=key("acme")).status_code == 404
    assert client.delete(f"/memories/{foreign}", params=q, headers=key("acme")).status_code == 404
    r = client.post("/feedback", headers=key("acme"), json={**q, "type": "decision", "content": "replaces it",
                                                            "supersedes": foreign})
    assert r.status_code == 400
    assert db.memories().find_one({"engagement_id": GLOBEX})["status"] == "active"


def test_only_admins_delete_engagements_or_create_them(client):
    assert client.delete(f"/engagements/{ACME}", params={"confirm": ACME}, headers=key("acme")).status_code == 403
    assert client.post("/engagements", json={"engagement_id": "new-client"}, headers=key("acme")).status_code == 403
    assert client.delete(f"/engagements/{ACME}", params={"confirm": "oops"}, headers=key("root")).status_code == 400


def test_user_id_comes_from_the_credential_not_the_body(client):
    r = client.post("/feedback", headers=key("acme"), json={"engagement_id": ACME, "type": "decision",
                                                            "content": "Accept the RTO", "user_id": "someone-else"})
    assert r.json()["owner_id"] == "ana"


def test_accesses_are_audited_without_content(client):
    client.post("/search", headers=key("acme"), json={"engagement_id": ACME, "query": "secret merger"})
    src = client.get("/sources", params={"engagement_id": ACME}, headers=key("acme")).json()[0]["_id"]
    client.get(f"/sources/{src}", headers=key("acme"))
    log = client.get(f"/engagements/{ACME}/audit", headers=key("root")).json()
    assert [(e["user_id"], e["action"], e["target"]) for e in log[:2]] == [("ana", "source.read", src),
                                                                          ("ana", "search", None)]
    assert all(e["request_id"] for e in log) and "merger" not in json.dumps(log)


def test_rate_limit_is_per_caller(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 1)
    body = {"engagement_id": ACME, "query": "ERR-4471", "mode": "text"}
    codes = [client.post("/search", json=body, headers={**key("acme"), "X-Forwarded-For": f"10.0.0.{i}"}).status_code
             for i in range(2)]
    assert codes == [200, 429]  # a forged address does not buy a new budget
    assert client.post("/search", json=body, headers=key("root")).status_code == 200


# ----------------------------------------------------------------------------- Identity-Aware Proxy

@pytest.fixture()
def iap(monkeypatch, two_tenants):
    """A signing key standing in for Google's, and a function that issues assertions with it."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from google.auth import crypt, jwt

    private = ec.generate_private_key(ec.SECP256R1())
    pem = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    signer = crypt.EsSigner(private, "kid-1")
    monkeypatch.setattr(settings, "iap_audience", "/projects/1/global/backendServices/2")
    monkeypatch.setattr(settings, "admin_users", ["lead@firm.com"])
    monkeypatch.setattr(auth, "_fetch_iap_keys", lambda: {"kid-1": pem.decode()})
    monkeypatch.setattr(auth, "_iap_keys", auth._KeyCache())

    def issue(email: str, **claims) -> dict:
        now = int(time.time())
        payload = {"iss": auth.IAP_ISSUER, "aud": settings.iap_audience, "email": email, "iat": now, "exp": now + 300}
        return {"X-Goog-IAP-JWT-Assertion": jwt.encode(signer, {**payload, **claims}).decode()}

    with TestClient(main.app) as c:
        yield c, issue


def test_iap_users_need_membership(iap):
    client, issue = iap
    ana, lead = issue("Ana@firm.com"), issue("lead@firm.com")
    assert client.get("/engagements", headers=ana).json() == []
    assert client.get("/sources", params={"engagement_id": ACME}, headers=ana).status_code == 404
    assert client.put(f"/engagements/{ACME}/members/ana@firm.com", json={"role": "viewer"},
                      headers=lead).status_code == 200
    assert client.get("/me", headers=ana).json() == {"user": "ana@firm.com", "admin": False, "engagements": [ACME]}
    assert client.get("/sources", params={"engagement_id": ACME}, headers=ana).status_code == 200
    # viewers read; asking costs money and needs analyst; managing access needs owner
    ask = {"engagement_id": ACME, "question": "What caused ERR-4471?"}
    assert client.post("/ask", json=ask, headers=ana).status_code == 403
    assert client.get(f"/engagements/{ACME}/members", headers=ana).status_code == 403
    client.put(f"/engagements/{ACME}/members/ana@firm.com", json={"role": "analyst"}, headers=lead)
    assert client.post("/ask", json=ask, headers=ana).status_code == 200
    client.delete(f"/engagements/{ACME}/members/ana@firm.com", headers=lead)
    assert client.post("/ask", json=ask, headers=ana).status_code == 404


def test_forged_or_foreign_iap_assertions_are_rejected(iap):
    client, issue = iap
    good = issue("lead@firm.com")["X-Goog-IAP-JWT-Assertion"]
    head, body, sig = good.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=="))
    forged = base64.urlsafe_b64encode(json.dumps({**claims, "email": "lead@firm.com", "x": 1}).encode()).decode()
    bad = [f"{head}.{forged.rstrip('=')}.{sig}", "garbage",
           issue("lead@firm.com", aud="/projects/1/global/backendServices/999")["X-Goog-IAP-JWT-Assertion"],
           issue("lead@firm.com", iss="https://evil.example")["X-Goog-IAP-JWT-Assertion"],
           issue("lead@firm.com", iat=1, exp=2)["X-Goog-IAP-JWT-Assertion"]]
    for token in bad:
        assert client.get("/me", headers={"X-Goog-IAP-JWT-Assertion": token}).status_code == 401
    assert client.get("/me", headers={"X-Goog-IAP-JWT-Assertion": good}).status_code == 200


# ----------------------------------------------------------------------------- redaction of structured rows

def test_csv_rows_are_redacted_before_storage(client, tmp_path):
    csv = "service,oncall_email,phone,db_password,minutes\npay-api,jane.doe@acme.com,+1 415 555 0134,hunter2,12\n"
    r = client.post("/ingest", data={"engagement_id": ACME}, headers=key("acme"),
                    files=[("files", ("oncall.csv", csv.encode(), "text/csv"))])
    res = wait_for_job(client, r.json(), headers=key("acme"))["result"]["results"][0]
    assert res["privacy_findings"] == ["email", "password", "phone"]
    stored = list(db.chunks().find({"source_id": f"{ACME}:oncall@v1"}, {"embedding": 0}))
    for secret in ("jane.doe", "415", "hunter2"):
        assert secret not in json.dumps(stored, default=str)
    assert stored[0]["fields"]["service"] == "pay-api" and stored[0]["fields"]["minutes"] == 12


# ----------------------------------------------------------------------------- worker service

def test_roles_split_public_and_internal_routes(mdb):
    api, worker = (TestClient(main.create_app(role)) for role in ("api", "worker"))
    assert api.post("/tasks/jobs", json={}).status_code == 404 and api.post("/events/gcs", json={}).status_code == 404
    assert worker.post("/tasks/jobs", json={}).status_code == 204
    assert worker.get("/engagements").status_code == 404 and worker.get("/").status_code == 404
    assert api.get("/healthz").json() == worker.get("/healthz").json() == {"ok": True}


def test_worker_accepts_only_configured_service_accounts(mdb, monkeypatch):
    monkeypatch.setattr(settings, "worker_invokers", ["jobs@proj.iam.gserviceaccount.com"])
    worker = TestClient(main.create_app("worker"))

    def token(email):
        claims = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
        return {"Authorization": f"Bearer e30.{claims}.SIGNATURE_REMOVED_BY_GOOGLE"}

    assert worker.post("/tasks/jobs", json={}).status_code == 403
    assert worker.post("/tasks/jobs", json={}, headers={"Authorization": "Bearer x"}).status_code == 403
    assert worker.post("/tasks/jobs", json={}, headers=token("intruder@proj")).status_code == 403
    assert worker.post("/tasks/jobs", json={}, headers=token(settings.worker_invokers[0])).status_code == 204


# ----------------------------------------------------------------------------- deleting a client

def test_purge_removes_every_trace_of_one_engagement(client, monkeypatch, tmp_path):
    for eng in (ACME, GLOBEX):
        (tmp_path / eng).mkdir()
        (tmp_path / eng / "raw.md").write_text("raw")
        client.post("/ask", headers=key("root"), json={"engagement_id": eng, "question": "What was the audit result?"})
        memory.remember(eng, "u", "decision", "Accept the current RTO")
        db.eval_runs().insert_one({"engagement_id": eng})
        for coll in db.CHECKPOINT_COLLECTIONS:  # written by LangGraph in production; contains evidence text
            db.checkpoints(coll).insert_one({"thread_id": f"{eng}:run-1", "checkpoint": "evidence"})
        db.embedding_cache().insert_one({"_id": f"only-{eng}", "engagements": [eng]})
        Repositories().members.set(eng, "x@firm.com", "analyst", by="root")
    db.embedding_cache().insert_one({"_id": "shared", "engagements": [ACME, GLOBEX]})
    monkeypatch.setattr(settings, "raw_sources_uri", str(tmp_path))

    r = client.delete(f"/engagements/{ACME}", params={"confirm": ACME}, headers=key("root"))
    job = wait_for_job(client, r.json(), headers=key("root"))
    assert job["status"] == "succeeded" and job["result"]["deleted"]["checkpoints"] == 1

    left = {name: sum(ACME in json.dumps(d, default=str) for d in db._db()[name].find())
            for name in (*db.COLLECTIONS, *db.CHECKPOINT_COLLECTIONS) if name not in ("audit", "jobs")}
    assert not any(left.values()), left
    assert db.jobs().count_documents({"engagement_id": ACME}) == 1  # the purge itself, until its TTL
    assert not (tmp_path / ACME).exists() and (tmp_path / GLOBEX / "raw.md").exists()
    assert db.embedding_cache().find_one({"_id": "shared"})["engagements"] == [GLOBEX]
    assert db.chunks().count_documents({"engagement_id": GLOBEX}) > 0
    assert db.audit().find_one({"action": "engagement.purge"})["user_id"] == "root"
