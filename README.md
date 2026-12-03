# delivery-demo

A minimal Python HTTP service

```
build (immutable tag <ver>-<sha12> + OCI labels)
  └─> deploy (snapshot config, recreate container)
        └─> verify: container image ID.  ready within timeout.  version+sha.  /work.
              ├─ pass → record as known-good, exit 0
              └─ fail → report reason + grouped logs → auto-rollback to known-good (image+config)
                        → verify again → exit 1 (or 3 if the rollback also failed)
```

| Doc | Purpose |
|---|---|
| [docs/SETUP-GUIDE.md](docs/SETUP-GUIDE.md) | Reproduce everything from a clean machine, step by step |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | Deploy / verify / recover, "what is running?", diagnostics, alert signals |
| [docs/DESIGN.md](docs/DESIGN.md) | One-page production design (AWS), DB changes, AI degradation, health semantics |
| [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md) | Written async walkthrough using the captured evidence |
| [evidence/](evidence/) | Real command output of the full scenario |

## Quick start

Prerequisites: Docker with Compose v2 **or** Podman (no Compose needed), Python 3.10+, git, bash,
curl. No pip packages are needed to run anything. Docker is used if both are installed; set
`CONTAINER_ENGINE=podman` to choose Podman.

```bash
git init -b main && git add -A && git commit -m init   # only if you got a zip (builds need a commit SHA)
./scripts/demo.sh                                       # ~1-2 min, must end with "DEMO PASSED"
```

## Repository layout

```
app/server.py             the service (stdlib only): /health/live /health/ready /version /work
Dockerfile                non-root, labelled image; identity baked in via build args
compose.yaml              single-service env (Docker; Podman uses matching `podman run` flags); read-only rootfs, cap_drop ALL, no-new-privileges
config/local.env          good runtime config (non-secret, committed)
config/release-b-broken.env   READINESS_FAIL=true -> the bad release
deploy/release.py         CLI: build | deploy | verify | status | rollback | logs | history | destroy
deploy/verify.py          the HTTP release checks (pure, unit-tested, reusable against any URL)
scripts/demo.sh           the A -> bad B -> detect -> rollback -> verify scenario, asserting exit codes
scripts/probe.py          client-side probe: measures the real interruption
tests/                    pytest tests (service, verifier, rollback selection, config guard, log summary, engine)
.github/workflows/ci.yml  lint+tests -> build, secret check, Trivy, demo, evidence artifact
```

## Commands

| Task | Command |
|---|---|
| Build a release | `python3 deploy/release.py build --version 1.0.0` → `delivery-demo:1.0.0-<sha12>` |
| Deploy + verify | `python3 deploy/release.py deploy --version 1.0.0 --config config/local.env` |
| Bad release | `python3 deploy/release.py deploy --version 1.1.0 --config config/release-b-broken.env` |
| What is running? | `python3 deploy/release.py status [--json]` · `curl localhost:8080/version` |
| Re-verify | `python3 deploy/release.py verify` |
| Roll back | `python3 deploy/release.py rollback [--to 1.0.0]` |
| Logs / audit | `python3 deploy/release.py logs [-f]` · `python3 deploy/release.py history` |
| Tests / lint | `./run.sh check` (needs `pip install -r requirements-dev.txt`) |

Exit codes: **0** verified · **1** deploy failed (restored, or left failed with
`--no-rollback`) · **2** usage/precondition, nothing changed · **3** failed and NOT
recovered, escalate. Details are in the [runbook](docs/RUNBOOK.md).


## AI assistance disclaimer

The scripts `scripts/demo.sh` and `run.sh` were created using Claude (Anthropic). The project
documentation (this README and the files in `docs/`) was also generated with Claude.
Podman support (in `deploy/release.py`, `tests/test_release.py`, and related changes to the
scripts and container files) was also added using Claude.
