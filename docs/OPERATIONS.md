# Operations

How Verity runs in production on Google Cloud: service levels, dashboards, alerts, runbooks and routine tasks.
Infrastructure is defined in [infra/terraform](../infra/terraform); rollouts happen through
[.github/workflows](../.github/workflows).

Two services run the same image:
- **verity-api** serves people: UI, search, reading, starting jobs. Reachable only through the load balancer.
- **verity-worker** runs jobs: agent runs, ingestion, purges. Reachable only by Pub/Sub and Eventarc.

## 1. Service level objectives

| SLI | Objective (28-day window) | Source |
|---|---|---|
| Availability: non-5xx share of API requests | ≥ 99.5% | Cloud Run `request_count` by `response_code_class` |
| Agent run, uncached | p95 ≤ 60 s | `/metrics`; worker `request_latencies` |
| `/search` latency | p95 ≤ 1.5 s | Cloud Run `request_latencies` |
| Waiting time in the queue | oldest job ≤ 10 min | Pub/Sub `oldest_unacked_message_age` |
| Grounding: answered briefs whose citations all resolve to verified evidence | 100% (enforced in code) | `agents/nodes.py`, eval `citation_precision` |
| Abstention on out-of-corpus questions | ≥ 0.9 on the golden set | `eval/run_eval.py --agent` |
| Cross-tenant leakage | 0 passages | eval `cross_tenant_leaks` |

Quality SLIs are measured by the evaluation harness on every release candidate. Latency and availability come
from platform metrics. A breached quality SLI blocks the release in the same way a failing test does.

## 2. Signals

- **Logs**: JSON in Cloud Logging format. Filter `jsonPayload.request_id="<id>"` to follow one request through the
  API and the worker: a job logs under the ID of the request that created it. Every response carries `X-Request-ID`.
- **Traces**: with `OTEL_EXPORTER=gcp`, every agent node and tool call is a Cloud Trace span carrying
  `llm.tokens_in`, `llm.tokens_out` and `llm.cost_usd`.
- **Run store**: `GET /runs/{id}?engagement_id=…` returns the full span tree, tool log, verifier verdict and the model
  that served each call. Failed runs are stored as well (status `error`), because their tokens were spent too.
- **Jobs**: `GET /jobs?engagement_id=…` lists status, attempts and the last error.
- **LLM metrics**: `GET /metrics?engagement_id=…` gives p50/p95 latency, cost per request, tokens/sec, status
  mix and a per-node breakdown.
- **Log-based metrics**: `verity/llm_fallback_served` (leading indicator of quota exhaustion and quality drift),
  `verity/search_unavailable`, `verity/dependency_unavailable`, `verity/purge`.

## 3. Alerts and runbooks

### 5xx spike
Alert: 5xx ratio above 5% for 10 minutes.
1. Logs Explorer: `severity>=ERROR resource.labels.service_name="verity-api"`, grouped by `request_id`.
2. **502** "model provider unavailable": every model in `MODEL_FALLBACKS` failed. Check the Vertex AI quota page and
   the provider status. Mitigation: add a model with spare quota to `MODEL_FALLBACKS` (env update, no rebuild).
3. **500** "internal error": a code fault. Read the logged traceback for that `request_id`. If it started with
   the latest revision, roll back (§4).
4. **503** "a backing service is unavailable": see the next two runbooks.
5. **504**: synchronous `POST /ask` hit `REQUEST_DEADLINE_S`. Ask the caller to use `POST /jobs/ask`.

### Search unavailable
Alert: any `search_unavailable` event. Production never replaces Atlas Search with a collection scan.
1. `GET /readyz` lists `missing_search_indexes`. Note that Atlas answers queries on a missing index with an empty
   result, not an error, so "no results for everyone" has the same cause.
2. Recreate them: `gcloud run jobs execute verity-setup --wait`. Building takes minutes; queries work afterwards.
3. Indexes exist but queries fail: check the search nodes in the Atlas UI (memory, disk) and the Atlas status page.

### Database unavailable
Alert: any `dependency_unavailable` event.
1. A single burst of a few seconds is a primary election. The driver retries; jobs are redelivered. Nothing to do.
2. Otherwise check the Atlas status, that `terraform output egress_ip` is on the access list, and the version of
   the `verity-mongodb-uri` secret.
3. Region outage or damaged data: §7.

### Job queue
Alerts: oldest job older than 10 minutes, or a job in the dead-letter topic.
1. `GET /jobs?engagement_id=…` or the `jobs` collection: `status`, `attempts`, `error`.
2. Jobs stay `queued`: the worker does not start (look at its revision and startup probe) or is at
   `worker_max_instances`.
3. Jobs stay `running` with a `lease_until` in the past: their workers died. They are taken over on the next delivery.
   Repeated deaths are usually memory; lower the concurrency or raise the limit.
4. Dead letters: read them with `gcloud pubsub subscriptions pull verity-jobs-dead-letters --limit 10`. After fixing the
   cause, republish the message to `verity-jobs`; running a job twice is safe.

### Latency
Alert: worker p95 above 120 s for 15 minutes.
1. `/metrics` per-node breakdown shows whether the time goes to `researcher` (retrieval or tool loops) or to the
   LLM-heavy nodes.
2. Gateway warnings `served by fallback model` together with 429 entries point to rate limiting. Raise the quota,
   or lower `worker_max_instances` so that fewer runs compete for it.
3. Slow `hybrid_search` spans point to Atlas. Run `python -m scripts.explain_query` and check the
   `numCandidates` and index status.

### Cost anomaly
Budget alerts fire at 50%, 90% and 100%. `/metrics` `cost_per_request_usd` by engagement finds the source. The
levers, in order:
1. semantic cache TTL (`CACHE_TTL_HOURS`)
2. `MODEL_STRONG` set to a Flash model
3. `MAX_REACT_STEPS` and `MAX_VERIFY_RETRIES`
4. `RATE_LIMIT_PER_MINUTE` and `worker_max_instances`

## 4. Deploy and roll back

Push a tag `vX.Y.Z`. [ci.yml](../.github/workflows/ci.yml) then:
1. runs every check, including the integration tests on a real MongoDB with Atlas Search;
2. builds one image and tests, scans and attests it;
3. deploys that digest to staging and runs `scripts/smoke_test.py` against it;
4. waits for a reviewer, then deploys the same digest to production: 10%, 50%, 100% of the traffic, five minutes each.

[deploy/rollout.sh](../deploy/rollout.sh) rolls both services back by itself when a step shows more than 2% server errors
or a crash. With little traffic a canary proves little; the startup probe and the staging check carry more weight then.

- **Roll back later**: `gcloud run services update-traffic verity-api --to-revisions <previous>=100 --region <region>`,
  and the same for `verity-worker`. Revisions are immutable, so this takes seconds and needs no rebuild.
- **Redeploy an earlier image**: run the `deploy` workflow by hand from a tag with the image digest.
- **Config-only change**: edit Terraform and apply. This creates new revisions.

## 5. Routine tasks

| Task | How |
|---|---|
| Start an engagement | `POST /engagements {"engagement_id": "...", "owner": "<email>"}` as administrator; the owner adds members with `PUT /engagements/{id}/members/{email} {"role": "analyst"}` |
| Let someone sign in | Add them to the group in `iap_members`. Access to engagements is separate (previous row) |
| Give a script access (production) | Add its service account to `iap_members` and as a member of the engagement. It calls the app with an [ID token for IAP](https://cloud.google.com/iap/docs/authentication-howto#authenticating_from_a_service_account) |
| Issue an API key (staging, or no load balancer) | `KEY=$(openssl rand -hex 24); printf '%s' "$KEY" \| sha256sum`, then add `{"sha256": "...", "user": "...", "role": "analyst", "engagements": ["..."]}` to the JSON list in the `verity-api-keys` secret and roll a new revision |
| Revoke an API key | Remove its entry, roll a new revision, disable the old secret version |
| Rotate the MongoDB credentials | Create the new Atlas user, add a secret version, roll a new revision, then delete the old user |
| See who accessed an engagement | `GET /engagements/{id}/audit` as its owner |
| **Delete a client's data** | `DELETE /engagements/{id}?confirm={id}` as administrator, then check that the job succeeded. It covers every collection, caches, agent checkpoints and raw files with their old versions. Backups keep the data until they expire (§7) |
| Change embedding model or dimension | Update the env, run the `verity-setup` job (rebuilds the vector indexes), re-ingest, re-run the eval and the ablation |
| Evaluate with real models | `gcloud run jobs execute verity-eval --wait` (about 30 minutes); results are in `GET /eval/history?engagement_id=eval-golden` |
| Add a golden question | Append to `eval/golden.jsonl` with a category and expected sources. CI picks it up. Re-save the baseline only with a reviewed justification |
| Backfill an engagement | Upload to `gs://<bucket>/<engagement>/` (Eventarc ingests each object), or `gcloud run jobs execute verity-ingest --args=-m,scripts.ingest,gs://<bucket>/<engagement>,--engagement,<engagement>` |

## 6. Data retention

| Data | Kept for |
|---|---|
| `runs`, agent checkpoints | 30 days (TTL) |
| `jobs` with their results | 7 days (TTL) |
| `answer_cache` | `CACHE_TTL_HOURS` |
| `embedding_cache` | `EMBEDDING_CACHE_TTL_DAYS` (90) |
| `audit` | 400 days; survives a purge, contains no content |
| Memories | optional per-item `expires_at`; deleted ones lose their embedding at once |
| Superseded source versions | until the engagement is purged; excluded from retrieval |
| Raw objects in GCS | 5 noncurrent versions |
| Uploads in the staging bucket | deleted after ingestion, at the latest after a day |
| Atlas backups | 8 weeks (§7) |

## 7. Backup and disaster recovery

| | Objective | How |
|---|---|---|
| Data loss (RPO) | ≤ 1 minute | continuous backup with a 7-day point-in-time window, plus daily (14 days) and weekly (8 weeks) snapshots |
| Recovery (RTO) | ≤ 2 hours | restore into a new cluster, switch one secret |
| Loss of one zone | no data loss, seconds of errors | three-node replica set; Cloud Run is regional |

These objectives are targets. They count as met only after a drill has shown it; run one every quarter and note the
measured times here.

**Damaged or deleted data** (bad deployment, wrong purge):
1. Stop writes: `gcloud run services update verity-worker --max-instances 0` and roll the API back if it caused this.
2. Atlas → Backup → Point in Time Restore: pick the minute before the damage and a **new** cluster as the target. Never
   restore over the live one, it is the only evidence of what happened.
3. Run `python -m scripts.setup_db` against the new cluster: search indexes are not part of a backup.
4. Compare document counts per engagement. If only one engagement is affected, copy its documents back instead of
   switching.
5. Otherwise add the new connection string as a secret version, roll both services and re-enable the worker.
6. Repeat purges made after the restore point; the audit log of the old cluster lists them (`engagement.purge`).

**Region outage** (Cloud Run or Atlas region down for longer than the RTO):
1. Restore the latest snapshot into a cluster in another region.
2. `terraform apply` with the other `region` and its own state prefix; the images are in Artifact Registry (if that
   region is down as well, rebuild from the tag).
3. Point the DNS record at the new load balancer address (`terraform output dns_record`).

Raw sources are in GCS, so the corpus can also be rebuilt by re-ingesting. Memories, members and audit only exist in
MongoDB.

**When to move to private networking:** traffic to Atlas is encrypted and limited to one address, but crosses Google's
public edge. If a client contract demands private connectivity, replace the access list in `atlas.tf` by a Private
Service Connect endpoint (dedicated cluster on GCP required) and remove the NAT.
