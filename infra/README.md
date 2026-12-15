# Infrastructure (Terraform, Google Cloud)

`infra/terraform` describes one environment. Staging and production are two GCP projects with the same configuration
and different variables. CI checks formatting, validates and runs `terraform test`, which builds both environments with
mocked providers and checks the security properties. It has not been applied to a real project in this version, so
expect to fix details on the first `apply`.

| File | Resources |
|---|---|
| `main.tf` | API and worker services, Pub/Sub queue with dead letters, Eventarc trigger, batch jobs (setup, ingest, eval), service accounts, secrets, buckets, image registry |
| `edge.tf` | Load balancer, certificate, Cloud Armor, Identity-Aware Proxy (when `domain` is set) |
| `network.tf` | VPC, Cloud NAT with one static egress address |
| `atlas.tf` | Cluster with point-in-time backups, access list with only the egress address (when `atlas_project_id` is set) |
| `cicd.tf` | Keyless access for GitHub Actions: a builder for `v*` tags, a deployer for approved environment jobs |
| `github.tf` | Reviewers and tag rule of the GitHub environment (when `github_reviewers` is set) |
| `monitoring.tf` | Alerts (errors, latency, queue age, dead letters, search and database outages, purges), budget |

## Bring-up

Once per environment, production first because it holds the image registry:

```bash
cd infra/terraform
ENV=production                                                   # then again with staging
cp $ENV.tfvars.example $ENV.tfvars                               # edit it
gcloud storage buckets create gs://<project>-tfstate --location us-central1 --uniform-bucket-level-access
terraform init -reconfigure -backend-config="bucket=<project>-tfstate" -backend-config="prefix=verity"
terraform apply -var-file=$ENV.tfvars
```

1. **Database.** With `atlas_project_id` Terraform creates the cluster; otherwise allow `terraform output egress_ip` on an
   existing one. Create a database user with `readWrite` on `verity` by hand: its password must not end up in the state.
2. **Secrets** (`terraform output secrets_to_populate`):
   ```bash
   printf '%s' "$MONGODB_URI" | gcloud secrets versions add verity-mongodb-uri --data-file=-
   # production needs no API keys, everyone signs in through IAP:  printf '[]' | gcloud secrets versions add ...
   KEY=$(openssl rand -hex 24)          # staging: administrator key for the smoke test; keep it for step 3
   HASH=$(printf '%s' "$KEY" | sha256sum | cut -d' ' -f1)
   printf '[{"sha256":"%s","user":"ops","role":"admin","engagements":["*"]}]' "$HASH" \
     | gcloud secrets versions add verity-api-keys --data-file=-
   ```
3. **GitHub.** Create the environment, set `terraform output github_environment_variables` as its variables and, on
   staging, `SMOKE_TEST_API_KEY` (the key from step 2) as its secret. From production also set
   `github_repository_variables` on the repository.
4. **Approval rules.** Unless `github_reviewers` manages them: GitHub → Settings → Environments → production → required
   reviewers, and deployment tags `v*`. Without these rules every tag deploys to production unattended.
5. **DNS** (production): create the record from `terraform output dns_record`. The certificate takes up to an hour.
6. **First release**: `git tag v2.0.0 && git push origin v2.0.0`.

The services cannot start before the secrets exist, and the API not before the search indexes do; the pipeline creates
the indexes before every rollout.

Rollouts and traffic splits belong to CI/CD, everything else to Terraform, which ignores image and traffic changes.

## Upgrading from version 1

Version 1 had a single service that nobody but service accounts could call. Version 2 replaces its service accounts and
the secret `verity-api-key`, so plan a short outage:
1. `python -m scripts.setup_db` adds the new collections and indexes. Existing data stays valid: engagements get their
   document on first use, and nobody but administrators has access until members are added.
2. Set `deletion_protection = false` for the first apply if Terraform wants to replace the old service.
3. Rows of CSV/JSON files were stored **unredacted** by version 1. `python -m scripts.redact_stored_rows` lists them, and
   with `--apply` redacts them in place, in every stored version, and deletes the runs and cached answers that quote them.
