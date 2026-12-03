# Production Design Note (AWS) — one page

```
GitHub Actions -- OIDC --> deploy role --> ECR (immutable tags, scan on push)
                                              │
Internet --> CloudFront/WAF --> ALB (public subnets, TLS, health check = /health/ready)
                                │
                     ECS Fargate service, 2+ tasks across 2 AZs (private subnets)
                       │ task role (least privilege)        │ egress via NAT
                       ▼                                    ▼
             RDS PostgreSQL Multi-AZ (isolated subnets)   AI provider API
             Secrets Manager / KMS     CloudWatch Logs + metrics, X-Ray/OTel
```

| Area | Decision |
|---|---|
| Compute and release | ECS Fargate: no cluster to operate, which fits a small team. Rolling deploys use the **ECS deployment circuit breaker with automatic rollback**, gated by the ALB health check on `/health/ready`, then the same `verify` smoke check runs from CI. A task definition revision is the "release record": image **digest** + env + secret ARNs. Blue/green with CodeDeploy comes later, if traffic shifting is needed. |
| Networking | Tasks and the DB sit in private subnets. Security groups: ALB→task :8080 only; task→RDS :5432 only. AI egress goes through NAT (later an egress proxy with an allowlist). VPC endpoints for ECR, S3, Logs and Secrets Manager cut NAT traffic. |
| IaC and environments | Terraform modules (network, service, database). **One AWS account per environment** (dev, staging, prod) under Organizations. Remote state in S3 with locking. `plan` runs on PR, `apply` on merge, and prod needs manual approval. The same image digest is promoted dev→staging→prod and never rebuilt. |
| Identity and secrets | GitHub OIDC → short-lived deploy role scoped to `ecs:UpdateService`/`RegisterTaskDefinition`, `iam:PassRole` on the two task roles, and the ECR repo. **Task role** gets `secretsmanager:GetSecretValue` on its own secret ARNs plus `kms:Decrypt`, and nothing else. The execution role is separate (image pull, logs). Secrets are injected at task start from Secrets Manager, with rotation. DB access uses IAM auth or a rotated secret. No long-lived keys anywhere. |
| Database backups | RDS Multi-AZ (HA, not a backup). Automated backups with 14-day PITR, plus daily AWS Backup copies to a **separate account with Vault Lock** (protects against ransomware and operator error). **Recovery verification**: a scheduled job restores the latest snapshot into a scratch instance each week, runs row-count and checksum queries plus the app smoke test against it, records the measured RTO/RPO, and alerts on failure. A backup is only trusted once it has been restored. |
| Observability | JSON logs (already tagged with version/sha) → CloudWatch Logs, 30-day retention. ALB metrics (5xx, latency, HealthyHostCount). Custom EMF metrics for AI calls (latency, 429s, tokens, cost) dimensioned by `version`. Sampled OTel traces. Deploy markers on dashboards. Alarms → paging (see RUNBOOK). |
| Main cost drivers | 1) **AI provider tokens** (variable, can dominate: budget alarms + quotas). 2) RDS Multi-AZ instance + storage. 3) **NAT Gateway** hours and GB (use VPC endpoints). 4) Fargate vCPU/GB-hours (right-size, Graviton, Savings Plans). 5) ALB LCUs. 6) Log ingestion (do not log successful probes, which the app already avoids). |

**Database change (expand/contract).** A breaking change is split across releases so that
version N-1 can always run against the current schema.
1. *Expand* (migration job before deploying N): additive only. Add a nullable column or new
   table, backfill in batches. N-1 ignores the new column.
2. *Deploy N*: writes both old and new shapes, reads the new one with a fallback.
3. *Contract* (release N+2, after N has been stable for a full rollback window): remove the
   old column.

**Application rollback** redeploys the previous image against the current schema. It takes
minutes, loses no data, and is the default. **Restoring a backup** is disaster recovery: a
point-in-time restore to a new instance, which loses every write after the restore point and
needs downtime and an incident decision. It is used only for data corruption or loss, never
to undo a deploy. Migrations never run inside app startup, so a rollback never triggers one.

**AI-provider degradation.** Bound everything:
- **Latency**: about 2 s connect and a total deadline of about 8 s, below the ALB/client timeout.
- **Retries**: at most 2, only on timeouts, 429 and 5xx, with exponential backoff and jitter,
  honouring `Retry-After`, plus a retry budget (retries ≤ 10% of calls) so they cannot
  multiply load.
- **Circuit breaker**: opens on an error or latency threshold and fails fast to a degraded
  response (cached, queued, or "AI temporarily unavailable").
- **Bulkhead**: a per-task semaphore on concurrent AI calls, so slow AI requests cannot
  exhaust the workers that serve every other endpoint.
- **Spend**: `max_tokens` caps, per-tenant rate limits and quotas, a daily budget alarm, and
  a feature-flag kill switch. Non-interactive work goes to SQS with a DLQ.

**Dependency health.**
- **Liveness: neither dependency.** If a DB or AI outage failed liveness, the orchestrator
  would restart every healthy task at once (crash loop plus thundering herd on recovery),
  turning a dependency blip into a full outage.
- **AI provider: not in readiness.** It is a shared, optional dependency. If it failed
  readiness, every task would go unready together, and the ALB would serve 5xx (or fail
  open) even for endpoints that do not use AI. Degrade the feature, and alert via the
  metrics above.
- **Database: readiness gates startup only** (connection pool established, schema version
  compatible), so new tasks never take traffic they cannot serve. After that, a DB outage
  does not flip readiness, because every replica shares the same DB and removing all of them
  from the LB helps nobody. Requests that need the DB fail fast with 503, and alert #2 fires.
- **Trade-off**: during a DB outage, the endpoints that do not need the DB stay available,
  at the cost of the LB not shedding traffic. That is correct while the failure is shared by
  all replicas.
