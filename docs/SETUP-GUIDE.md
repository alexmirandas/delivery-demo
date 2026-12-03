# Setup Guide — reproduce the scenario from zero

Goal: on a clean machine, in under 10 minutes, build two releases, deploy the good
one, attempt the bad one, watch it be detected and rolled back, and verify the
restored release.

---

## 1. Prerequisites

| Tool | Version | Check |
|---|---|---|
| **Either** Docker Engine / Docker Desktop | 24+ with the Compose v2 plugin | `docker version && docker compose version` |
| **or** Podman (no Compose needed) | tested with 5.8 | `podman info` |
| Python | 3.10+ (host tooling, standard library only) | `python3 --version` |
| Git | any | `git --version` |
| curl, bash | any | `curl --version` |

Platform notes:

- **macOS**: install Docker Desktop and start it. `brew install python git` if needed.
- **Linux**: install Docker Engine. Your user must be able to run `docker` without sudo
  (`sudo usermod -aG docker $USER`, then log out and back in).
- **Linux with Podman** (the default on Fedora): `sudo dnf install podman`. No daemon, group or sudo is
  needed to run it. Rootless containers may stop when you log out; to keep them running, use
  `loginctl enable-linger $USER`. To restart them after a reboot, also use
  `systemctl --user enable podman-restart.service`.
- **Windows**: use **WSL2** (Ubuntu) with Docker Desktop's WSL integration enabled, and run
  everything from the WSL shell. Native PowerShell is not supported by `scripts/demo.sh`.

**Choosing an engine:** Docker is used if both are installed. Override with
`export CONTAINER_ENGINE=podman` (or `docker`). `python3 deploy/release.py engine` prints the choice.
The engines do not share images or containers, so run `./run.sh clean` **before** switching.
With Podman, write `docker` commands in this guide as `podman`.

Do not put quotes around values in `config/*.env`: Compose strips them, Podman keeps them.

Port **8080** must be free on the host (override with `DEPLOY_PORT=8090`).

The service and release tool need **no pip install**. Dev tools (pytest, ruff) are only
needed to run tests and lint.

---

## 2. Get the code and give it a git history

Releases are tied to a commit SHA, so the build refuses to run outside a git repository.

**Option A: you received a zip**

```bash
unzip delivery-demo.zip && cd delivery-demo
git init -b main
git add -A
git commit -m "Initial import of delivery workflow"
```

**Option B: from your GitHub repository**

```bash
git clone https://github.com/<you>/delivery-demo.git && cd delivery-demo
```

---

## 3. (Optional) Run the fast checks

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
./run.sh check        # ruff lint + format check + pytest
```

---

## 4. Run the full demonstration
```bash
./scripts/demo.sh     # or: ./run.sh demo
```

What it does, and the exit code each step **must** return (the script asserts them):

| Step | Command (run by the script) | Expected |
|---|---|---|
| 0 | `release.py destroy` (reset the `demo` env) | — |
| 1 | `release.py build --version 1.0.0` and `--version 1.1.0` | images `delivery-demo:<ver>-<sha12>` |
| 2 | `release.py deploy --version 1.0.0 --config config/local.env` | **exit 0** |
| 3 | `release.py deploy --version 1.1.0 --config config/release-b-broken.env` | **exit 1**, automatic rollback to 1.0.0 |
| 4 | `release.py status` + `curl /version` | live version is 1.0.0 |
| 5 | `release.py verify` + `curl -i /work` | **exit 0**, HTTP 200 |
| 6 | probe output | client-side view of the outage |
| 7 | deploy 1.1.0 `--no-rollback`, then `release.py rollback` | **exit 1**, then **exit 0** |
| 8–9 | `release.py history`, `release.py logs` | audit trail, JSON logs |

The last line must be `DEMO PASSED`. The full output is saved to
`evidence/demo-output.txt`, and the client-side probe to `evidence/probe-output.txt`.

The first build downloads `python:3.12-slim` (about 50 MB). Later runs reuse the images.

---

## 5. Reproduce it by hand, step by step

```bash
# Build two immutable releases from the current commit
python3 deploy/release.py build --version 1.0.0
python3 deploy/release.py build --version 1.1.0
docker images --filter label=org.opencontainers.image.title=delivery-demo

# Version A: good config
python3 deploy/release.py deploy --version 1.0.0 --config config/local.env
echo "exit=$?"                                     # 0

# In a second terminal, optionally watch what a client sees
python3 scripts/probe.py

# Version B: readiness fails (READINESS_FAIL=true in its config)
python3 deploy/release.py deploy --version 1.1.0 --config config/release-b-broken.env
echo "exit=$?"                                     # 1  (failed, but service restored)

# What exactly is running?
python3 deploy/release.py status
curl -s localhost:8080/version
curl -si localhost:8080/work

# Independent verification of the restored release
python3 deploy/release.py verify; echo "exit=$?"   # 0
python3 deploy/release.py history
```

To try the **manual** recovery path instead of the automatic one:

```bash
python3 deploy/release.py deploy --version 1.1.0 --config config/release-b-broken.env --no-rollback
python3 deploy/release.py status        # status=FAILED, docker-health=healthy (!)
python3 deploy/release.py rollback      # restores 1.0.0 image AND its config snapshot
```

Shortcuts: `VERSION=1.0.0 ./run.sh build`, `VERSION=1.1.0 CONFIG=config/release-b-broken.env ./run.sh deploy`,
`./run.sh status`, `./run.sh verify`, `./run.sh rollback`, `./run.sh logs`, `./run.sh history`.

The default environment for manual commands is `local`; the demo uses `demo`. Select one
with `--env NAME` or `DEPLOY_ENV=NAME`.

---

## 6. Run it in GitHub Actions

```bash
gh repo create delivery-demo --private --source . --push
# or: git remote add origin git@github.com:<you>/delivery-demo.git && git push -u origin main
```

The workflow `.github/workflows/ci.yml` runs on every push and pull request:

1. **checks**: ruff, pytest, `bash -n`.
2. **delivery**: build the image, check its labels, check for secret-looking values in its
   history, run a Trivy scan, then run `scripts/demo.sh`. The demo asserts every exit code.
   It uploads `evidence/` and the release history as an artifact. A failed check also
   appears as an annotation and in the job summary table.

---

## 7. Clean up

```bash
./run.sh clean                               # removes containers + .releases/ state for local and demo
docker images -q --filter label=org.opencontainers.image.title=delivery-demo | xargs -r docker rmi
```

---

## 8. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `not a git repository with at least one commit` | Run step 2: `git init && git add -A && git commit -m init` |
| `uncommitted changes in app/ or Dockerfile` | Commit first. For a throwaway build, add `--allow-dirty` (the tag gets a `-dirty` suffix) |
| `Bind for 0.0.0.0:8080 failed: port is already allocated` | `DEPLOY_PORT=8090 ./scripts/demo.sh` |
| `failed to resolve ... python:3.12-slim` (no Docker Hub access) | Point at a mirror or internal registry: `BASE_IMAGE=myregistry/python:3.12-slim ./scripts/demo.sh` |
| `version X matches several images` | The same version was built from several commits and none is checked out. Pass `--image delivery-demo:<ver>-<sha>` |
| `no container engine found` | Install Docker or Podman (section 1) |
| `address already in use` / `rootlessport` (Podman) | `DEPLOY_PORT=8090 ./scripts/demo.sh` |
| `permission denied ... docker.sock` | Add your user to the `docker` group, or start Docker Desktop |
| Demo is slow at step 3 | Expected: the bad release gets the full readiness timeout (20 s) before it is rejected. Lower it with `READY_TIMEOUT=10` |
