# Runbook, delivery-demo

For the on-call or releasing engineer. Every command is `python3 deploy/release.py <cmd>`
(or the `./run.sh` equivalent). Add `--env <name>` for any environment other than `local`.

## Exit codes (scripts and CI rely on these)

| Code | Meaning | What to do |
|---|---|---|
| 0 | Release verified (ready + right version + functional) | Nothing |
| 1 | Deployment **failed** verification. The output says whether the service was restored (automatic rollback) or left on the failed release (`--no-rollback`) | Read the FAIL line, fix, redeploy |
| 2 | Usage or precondition error. **Nothing was changed** | Fix the command, config, or build |
| 3 | **Failed and NOT recovered**: rollback failed, or there is no known-good release. **The environment is unhealthy** | Escalate now. Run `status` and `logs`, then `rollback --to <version>` |

## Deploy

```bash
release.py build  --version 1.2.0                        # image delivery-demo:1.2.0-<sha12>; refuses a dirty tree
release.py deploy --version 1.2.0 --config config/local.env
```

The deploy:

1. Validates the config. Secret-looking keys are rejected.
2. Snapshots the config read-only to `.releases/<env>/configs/`.
3. Recreates the container.
4. Verifies, with a bound on time:

| Check | Passes when |
|---|---|
| container | running, with the exact image ID that was resolved (not just the tag) |
| readiness | `/health/ready` returns 200 within `--timeout` (default 20 s) |
| version | `/version` reports the expected version **and** git SHA |
| functional /work | returns 200 `{"status":"ok"}` from the expected version |

All checks run even after one fails, because the combination is the diagnosis. Example:
"serves /work but never ready" points at config or a dependency, not a crash.

On failure the tool prints the failing check with the last response, then a grouped
container-log summary, then rolls back automatically. Pass `--no-rollback` to keep the
bad release running for debugging.

**Expected interruption** (single replica, recreate strategy, measured in the demo):

- Successful deploy: about 0.7 s of refused connections, plus the warm-up period
  (`STARTUP_DELAY_SECONDS`, 2 s) during which the release answers but is not ready.
- Failed deploy with rollback: two container swaps (about 1.5–1.8 s of refused connections in
  total) plus the verification window (up to `--timeout`). Locally nothing stops the
  unready release from receiving requests during that window. A production load balancer
  would.

## Verify and recover

```bash
release.py verify                    # re-run every check against what state says is running
release.py rollback                  # failed current -> last known-good; healthy current -> the one before it
release.py rollback --to 1.0.0       # a specific known-good version
```

Rollback restores **image + config snapshot** as a pair, then runs the same verification.
It never re-reads `config/*.env`, which may have changed since that release was deployed.
Secrets come from the environment at deploy time and are not part of the snapshot.

If rollback says `image ... is no longer present locally`, rebuild that version from its
commit (`git checkout <sha> && release.py build --version X`), then `rollback --to X`.

## What exactly is running?

```bash
release.py status          # human-readable
release.py status --json   # for scripts
curl -si localhost:8080/version          # every response also carries the X-App-Version header
docker inspect <container> --format '{{json .Config.Labels}}'   # OCI version + revision labels (or: podman inspect)
```

`status` cross-checks three independent sources: the recorded release (state file), the
running container's image ID and labels, and the live `/version`. If they disagree it
prints `matches record: NO - drift!`. That means someone changed the environment outside
the tool: redeploy or roll back explicitly.

Note: `docker-health=healthy` only means the **process is alive** (the image's HEALTHCHECK
probes liveness; the field has the same name under Podman). It is **not** a release verdict. The demo shows a FAILED release with
docker-health=healthy.

## Where to find diagnostic output

| Source | Command / location | Contains |
|---|---|---|
| Deploy output | stdout of `release.py deploy` (in CI: job log, job summary table, `::error::` annotations) | each check with the reason, timings, log summary |
| App logs | `release.py logs [--tail N] [-f]` | one JSON line per event, each tagged with `version`, `git_sha`, `env`, `host`. Only failing probes are logged |
| Audit trail | `release.py history`, `.releases/<env>/history.jsonl` | every deploy, failure, and rollback, with timestamps and durations |
| Current state | `.releases/<env>/state.json` | current release + known-good stack (last 5) |
| Client view | `python3 scripts/probe.py` | version changes, refused connections, time served by an unready release |
| CI evidence | the `delivery-evidence-<sha>` artifact | demo output, probe output, history, state |

Useful filter, warnings and errors only: `release.py logs --tail 500 | grep -E '"level":"(WARNING|ERROR)"'`

## Production alert signals

| # | Signal | Why it matters | First action |
|---|---|---|---|
| 1 | **Ready targets < desired** for more than 2 min (ALB HealthyHostCount, or deploy verification failed / exit 3) | Capacity is gone or going. If every target is unready, users get 5xx on every endpoint | `status` + `history`: did a deploy just happen? If yes, `rollback`. If no deploy happened, check logs for the readiness `reason`, then dependency dashboards |
| 2 | **5xx ratio on user endpoints > 2% for 5 min**, broken down by `version` | Direct user impact. The version breakdown separates a bad release from a bad dependency | If errors are concentrated in the newest version, roll back first and debug after. If they are spread across versions, it is probably a dependency (DB or AI provider): check its health and the circuit-breaker state |
| 3 | **AI provider: p95 latency > budget, or 429/5xx rate > 5%, or spend burn rate > daily budget pace** | Slow upstream calls tie up workers and spread into unrelated endpoints, and retries multiply cost | Confirm on the provider's status page. Verify the breaker opened and the degraded mode is serving. If spend is spiking, enable the kill-switch flag for non-essential AI features |
