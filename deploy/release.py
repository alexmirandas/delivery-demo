#!/usr/bin/env python3
"""Release tool: build, deploy, verify, roll back and inspect the service.

One entry point used by engineers on their laptops AND by CI, so "it passed in
CI" and "it works when I deploy" exercise the same logic.

    release.py build    --version 1.0.0
    release.py deploy   --version 1.0.0 --config config/local.env
    release.py verify                       # re-check what is running now
    release.py status [--json]              # what exactly are we running?
    release.py rollback [--to 1.0.0]        # restore a known-good release
    release.py logs [--tail 50] [--follow]
    release.py history
    release.py destroy                      # tear down env + local state

Exit codes (stable, scripts and CI rely on them):
    0  success
    1  deployment/verification FAILED (service restored by rollback, or left
       on the failed release when --no-rollback was given)
    2  usage / precondition error (nothing was changed)
    3  FAILED AND NOT RECOVERED: rollback failed or no known-good release.
       The environment is unhealthy: escalate.

Python standard library only. Needs Docker with the compose plugin, or Podman
(no compose needed). CONTAINER_ENGINE=docker|podman overrides auto-detection.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify import FAIL, PASS, Check, Report, http_get, verify_release  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "compose.yaml"
STATE_ROOT = Path(os.environ.get("RELEASE_STATE_DIR", ROOT / ".releases"))
IMAGE_NAME = os.environ.get("IMAGE_NAME", "delivery-demo")
DEFAULT_PORT = int(os.environ.get("DEPLOY_PORT", "8080"))
DEFAULT_READY_TIMEOUT = float(os.environ.get("READY_TIMEOUT", "20"))
KNOWN_GOOD_KEEP = 5

EXIT_OK, EXIT_DEPLOY_FAILED, EXIT_USAGE, EXIT_NOT_RECOVERED = 0, 1, 2, 3

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
SECRET_KEY_RE = re.compile(r"(SECRET|PASSWORD|PASSWD|TOKEN|API_KEY|PRIVATE_KEY|CREDENTIAL)", re.I)
LABEL_PREFIX = "org.opencontainers.image"


class ReleaseError(Exception):
    def __init__(self, message: str, exit_code: int = EXIT_USAGE):
        super().__init__(message)
        self.exit_code = exit_code


# --------------------------------------------------------------------------- output


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(f"[release {datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def banner(msg: str) -> None:
    line = "=" * max(60, len(msg) + 4)
    print(f"\n{line}\n  {msg}\n{line}", flush=True)


def gh_annotation(level: str, msg: str) -> None:
    """Surface failures at the top of the GitHub Actions run page."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level}::{msg}", flush=True)


def gh_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n\n")


# --------------------------------------------------------------------------- shell


def run(cmd: list[str], env: dict | None = None, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [str(c) for c in cmd],
            cwd=ROOT,
            env=env,
            check=check,
            text=True,
            capture_output=capture,
        )
    except FileNotFoundError as exc:
        raise ReleaseError(f"required tool not found: {cmd[0]} ({exc})") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip() if capture else ""
        raise ReleaseError(f"command failed ({exc.returncode}): {' '.join(map(str, cmd))}\n{detail}".rstrip()) from exc


@lru_cache(maxsize=1)
def engine() -> str:
    """Container engine command: CONTAINER_ENGINE, else docker, else podman."""
    chosen = os.environ.get("CONTAINER_ENGINE", "").strip()
    if chosen:
        if chosen not in ("docker", "podman"):
            raise ReleaseError(f"CONTAINER_ENGINE must be 'docker' or 'podman', got {chosen!r}")
        if not shutil.which(chosen):
            raise ReleaseError(f"CONTAINER_ENGINE={chosen} but {chosen!r} is not installed")
        return chosen
    if shutil.which("docker"):
        # Fedora's podman-docker package installs a `docker` command that is really Podman.
        version = run(["docker", "--version"], capture=True, check=False).stdout
        if "podman" not in version.lower() or not shutil.which("podman"):
            return "docker"
    if shutil.which("podman"):
        return "podman"
    raise ReleaseError("no container engine found: install Docker (with the compose plugin) or Podman")


def engine_json(*args: str):
    out = run([engine(), *args], capture=True, check=False)
    if out.returncode != 0:
        return None
    return json.loads(out.stdout)


# --------------------------------------------------------------------------- git / images


def git_identity() -> tuple[str, bool]:
    """Full commit SHA and whether files that end up in the image are modified."""
    res = run(["git", "rev-parse", "HEAD"], capture=True, check=False)
    if res.returncode != 0:
        raise ReleaseError(
            "not a git repository with at least one commit; releases must map to a source revision.\n"
            "  fix: git init && git add -A && git commit -m 'initial commit'"
        )
    sha = res.stdout.strip()
    # Only paths that are copied into the image matter for reproducibility.
    dirty = run(["git", "status", "--porcelain", "--", "app", "Dockerfile", ".dockerignore"], capture=True).stdout.strip()
    return sha, bool(dirty)


def image_inspect(ref: str) -> dict | None:
    data = engine_json("image", "inspect", ref)
    return data[0] if data else None


def image_labels(info: dict) -> dict:
    return (info.get("Config") or {}).get("Labels") or {}


def resolve_image(version: str, explicit_ref: str | None) -> dict:
    """Find the immutable image for a version. Returns {ref, id, version, git_sha}."""
    if explicit_ref:
        candidates = [explicit_ref]
    else:
        out = run(
            [
                engine(),
                "images",
                "--filter",
                f"label={LABEL_PREFIX}.title=delivery-demo",
                "--filter",
                f"label={LABEL_PREFIX}.version={version}",
                "--format",
                "{{.Repository}}:{{.Tag}}",
            ],
            capture=True,
        ).stdout.split()
        candidates = sorted({c for c in out if "<none>" not in c})
    if not candidates:
        raise ReleaseError(f"no image found for version {version}. Build it first:\n  python3 deploy/release.py build --version {version}")
    if len(candidates) > 1:
        # Same version built from several commits (normal in a local edit/commit
        # loop). Prefer the checked-out commit, and say so; otherwise refuse to guess.
        head = run(["git", "rev-parse", "HEAD"], capture=True, check=False).stdout.strip()
        at_head = [c for c in candidates if head and c.endswith(f"-{head[:12]}")]
        if len(at_head) == 1:
            others = ", ".join(c for c in candidates if c != at_head[0])
            log(f"version {version} has several builds; using the one for checked-out commit {head[:12]} (ignoring: {others})")
            candidates = at_head
    if len(candidates) > 1:
        raise ReleaseError(
            f"version {version} matches several images (built from different commits):\n  "
            + "\n  ".join(candidates)
            + "\nPass --image <ref> to choose one explicitly."
        )
    ref = candidates[0]
    info = image_inspect(ref)
    if not info:
        raise ReleaseError(f"image {ref} not found locally")
    labels = image_labels(info)
    if labels.get(f"{LABEL_PREFIX}.version") != version:
        raise ReleaseError(f"image {ref} is labelled version {labels.get(f'{LABEL_PREFIX}.version')!r}, not {version!r}")
    return {"ref": ref, "id": info["Id"], "version": version, "git_sha": labels.get(f"{LABEL_PREFIX}.revision", "unknown")}


# --------------------------------------------------------------------------- state


class StateStore:
    """Per-environment release state on local disk.

    state.json    current release + stack of known-good releases
    history.jsonl append-only audit trail of every deploy/rollback
    configs/      immutable snapshot of each release's runtime config
    """

    def __init__(self, env: str):
        self.env = env
        self.dir = STATE_ROOT / env
        self.file = self.dir / "state.json"
        self.history_file = self.dir / "history.jsonl"
        self.configs = self.dir / "configs"

    def load(self) -> dict:
        if not self.file.exists():
            return {"environment": self.env, "current": None, "known_good": []}
        return json.loads(self.file.read_text())

    def save(self, state: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        tmp.replace(self.file)  # atomic: never leave half-written state

    def event(self, kind: str, **fields) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.history_file.open("a") as fh:
            fh.write(json.dumps({"ts": now_iso(), "event": kind, "env": self.env, **fields}) + "\n")

    def snapshot_config(self, source: Path, release_id: str) -> tuple[Path, str]:
        self.configs.mkdir(parents=True, exist_ok=True)
        dest = self.configs / f"{release_id}.env"
        shutil.copyfile(source, dest)
        dest.chmod(0o444)
        return dest, hashlib.sha256(dest.read_bytes()).hexdigest()


def validate_config(path: Path) -> None:
    if not path.is_file():
        raise ReleaseError(f"config file not found: {path}")
    for n, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ReleaseError(f"{path}:{n}: expected KEY=VALUE, got {line!r}")
        key = line.split("=", 1)[0].strip()
        if SECRET_KEY_RE.search(key):
            raise ReleaseError(
                f"{path}:{n}: key {key!r} looks like a secret. Runtime config files are committed and "
                "snapshotted; pass secrets through the environment / secret store instead."
            )


def select_rollback_target(state: dict, to_version: str | None = None) -> dict | None:
    """Pick the release to restore.

    - explicit --to: newest known-good release with that version
    - current release unhealthy: the newest known-good release
    - current release healthy: the known-good release before it
    """
    known = state.get("known_good", [])
    if to_version:
        matches = [r for r in known if r["version"] == to_version]
        return matches[-1] if matches else None
    current = state.get("current")
    if current and current.get("status") == "healthy":
        older = [r for r in known if r["id"] != current["id"]]
        return older[-1] if older else None
    return known[-1] if known else None


# --------------------------------------------------------------------------- container env


def project_name(env: str) -> str:
    return f"delivery-demo-{env}"


def compose_cmd(env: str, release: dict, *args: str) -> None:
    proc_env = os.environ.copy()
    proc_env.update(
        IMAGE_REF=release["image_ref"],
        RUNTIME_ENV_FILE=str((ROOT / release["config_snapshot"]).resolve()),
        HOST_PORT=str(release["port"]),
    )
    run(["docker", "compose", "-f", COMPOSE_FILE, "-p", project_name(env), *args], env=proc_env)


def podman_run_cmd(env: str, release: dict) -> list[str]:
    """Podman equivalent of compose.yaml. Keep the two in sync (tests check this)."""
    project = project_name(env)
    return [
        "podman",
        "run",
        "--detach",
        "--replace",
        "--pull=never",  # only run the exact local image that was resolved
        f"--name={project}-api-1",
        # Same labels compose sets, so container lookup is identical on both engines.
        f"--label=com.docker.compose.project={project}",
        "--label=com.docker.compose.service=api",
        f"--env-file={(ROOT / release['config_snapshot']).resolve()}",
        "--env=AI_PROVIDER_API_KEY",  # value comes from the process env, so it is never in argv
        f"--publish={release['port']}:8080",
        "--restart=unless-stopped",
        "--read-only",
        "--read-only-tmpfs=false",  # only /tmp is writable, as in compose.yaml
        "--tmpfs=/tmp",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--stop-timeout=10",
        "--log-driver=k8s-file",
        "--log-opt=max-size=10m",
        release["image_ref"],
    ]


def start_container(env: str, release: dict) -> None:
    if engine() == "podman":
        proc_env = os.environ.copy()
        proc_env.setdefault("AI_PROVIDER_API_KEY", "")
        run(podman_run_cmd(env, release), env=proc_env)
    else:
        compose_cmd(env, release, "up", "-d", "--force-recreate", "--remove-orphans")


def remove_container(env: str) -> None:
    if engine() == "podman":
        run(["podman", "rm", "--force", "--ignore", f"{project_name(env)}-api-1"], check=False)
        return
    proc_env = os.environ.copy()
    proc_env.update(IMAGE_REF="unused", RUNTIME_ENV_FILE=os.devnull, HOST_PORT="0")
    run(["docker", "compose", "-f", COMPOSE_FILE, "-p", project_name(env), "down", "--remove-orphans"], env=proc_env, check=False)


def find_container(env: str) -> str | None:
    out = run(
        [
            engine(),
            "ps",
            "-a",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project_name(env)}",
            "--filter",
            "label=com.docker.compose.service=api",
        ],
        capture=True,
    ).stdout.split()
    return out[0] if out else None


def container_info(env: str) -> dict | None:
    cid = find_container(env)
    if not cid:
        return None
    data = engine_json("inspect", cid)
    if not data:
        return None
    c = data[0]
    st = c.get("State", {})
    labels = (c.get("Config") or {}).get("Labels") or {}
    return {
        "id": c["Id"][:12],
        "name": c.get("Name", "").lstrip("/"),
        "image_ref": (c.get("Config") or {}).get("Image"),
        "image_id": c.get("Image"),
        "status": st.get("Status"),
        "running": st.get("Running", False),
        "restart_count": c.get("RestartCount", 0),
        "started_at": st.get("StartedAt"),
        "docker_health": (st.get("Health") or {}).get("Status", "n/a"),
        "label_version": labels.get(f"{LABEL_PREFIX}.version"),
        "label_revision": labels.get(f"{LABEL_PREFIX}.revision"),
    }


def check_container(env: str, expected_image_id: str) -> Check:
    info = container_info(env)
    if not info:
        return Check("container", FAIL, "no container found for this environment")
    if not info["running"]:
        return Check("container", FAIL, f"container {info['id']} is {info['status']}")
    if info["image_id"] != expected_image_id:
        return Check("container", FAIL, f"running image {info['image_id'][:19]} != expected {expected_image_id[:19]}")
    return Check("container", PASS, f"{info['id']} running image {expected_image_id[:19]}")


def container_abort_reason(env: str) -> str | None:
    info = container_info(env)
    if not info:
        return "container disappeared"
    if not info["running"]:
        return f"container is {info['status']}"
    if info["restart_count"]:
        return f"container restarted {info['restart_count']}x (crash loop?)"
    return None


LOG_CONTEXT_FIELDS = ("readiness_fail", "startup_delay_seconds", "ai_provider_key_configured", "signal", "port")


def summarize_logs(lines: list[str], max_groups: int = 15) -> list[str]:
    """Group repeated JSON log lines so the cause is not buried under probe noise.

    A raw `tail` during a failed deploy is mostly identical health-probe lines and
    can push out the one line that explains the failure (e.g. the startup line
    with readiness_fail=true). Grouping by (level, msg, path, status, reason)
    keeps every distinct event, in order of first appearance, with a count.
    """
    groups: dict[tuple, dict] = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            d = {"level": "RAW", "msg": line[:200]}
        key = (d.get("level"), d.get("msg"), d.get("path"), d.get("status"), d.get("reason"))
        g = groups.setdefault(key, {"count": 0, "first": d.get("ts", ""), "rec": d})
        g["count"] += 1
        g["last"] = d.get("ts", "")

    # Warnings/errors and startup lines are always kept; routine lines fill the rest.
    def important(g):
        return g["rec"].get("level") in ("WARNING", "ERROR", "CRITICAL", "RAW") or g["rec"].get("msg") in ("starting", "stopped")

    ordered = list(groups.values())
    keep = [g for g in ordered if important(g)]
    keep += [g for g in ordered if not important(g)][: max(0, max_groups - len(keep))]
    keep.sort(key=lambda g: g["first"])

    out = []
    for g in keep:
        r = g["rec"]
        parts = [f"{g['count']:>4}x", f"{r.get('level', ''):<7}", f"v{r.get('version', '?')}", r.get("msg", "")]
        if r.get("path"):
            parts.append(f"{r.get('method', '')} {r['path']} -> {r.get('status')}")
        if r.get("reason"):
            parts.append(f"reason={r['reason']!r}")
        ctx = {k: r[k] for k in LOG_CONTEXT_FIELDS if k in r}
        if ctx:
            parts.append(json.dumps(ctx))
        span = g["first"][11:23] if g["count"] == 1 else f"{g['first'][11:23]} .. {g['last'][11:23]}"
        out.append(f"  {span:<27} " + "  ".join(parts))
    return out


def print_container_logs(env: str) -> None:
    cid = find_container(env)
    if not cid:
        log("no container logs available")
        return
    res = run([engine(), "logs", "--tail", "2000", cid], capture=True, check=False)
    lines = (res.stdout + res.stderr).splitlines()
    print(f"\n--- log summary for container {cid[:12]} ({len(lines)} lines, repeats grouped) ---", flush=True)
    print("\n".join(summarize_logs(lines)), flush=True)
    print(f"--- raw logs: python3 deploy/release.py logs --env {env} --tail 100 ---\n", flush=True)


def base_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


# --------------------------------------------------------------------------- core flows


def roll_out(store: StateStore, release: dict, timeout: float) -> Report:
    """Replace the running container with `release` and verify it end to end."""
    log(f"starting {release['image_ref']} with config {release['config_snapshot']}")
    t0 = time.monotonic()
    # Recreate = stop old, start new. Expected interruption: a few seconds plus
    # time-to-ready. Single replica locally; zero-downtime is out of scope.
    start_container(store.env, release)
    log(f"container started in {time.monotonic() - t0:.1f}s - that is NOT success yet; verifying (timeout {timeout:.0f}s)")
    pre = [check_container(store.env, release["image_id"])]
    report = verify_release(
        base_url(release["port"]),
        expected_version=release["version"],
        expected_sha=release["git_sha"],
        ready_timeout_s=timeout,
        pre_checks=pre,
        abort_check=lambda: container_abort_reason(store.env),
    )
    return report


def restore(store: StateStore, target: dict, timeout: float, reason: str) -> bool:
    banner(f"ROLLBACK -> {target['version']} ({target['git_sha'][:12]})")
    log(f"reason: {reason}")
    if not image_inspect(target["image_ref"]):
        log(f"cannot roll back: image {target['image_ref']} is no longer present locally")
        store.event("rollback_failed", target=target["id"], reason="image missing")
        return False
    if not (ROOT / target["config_snapshot"]).exists():
        log(f"cannot roll back: config snapshot {target['config_snapshot']} is missing")
        store.event("rollback_failed", target=target["id"], reason="config snapshot missing")
        return False

    store.event("rollback_started", target=target["id"], version=target["version"], reason=reason)
    t0 = time.monotonic()
    report = roll_out(store, target, timeout)
    print(report.render(), flush=True)
    state = store.load()
    if report.passed:
        restored = {**target, "status": "healthy", "restored_at": now_iso()}
        state["current"] = restored
        store.save(state)
        store.event("rollback_succeeded", target=target["id"], version=target["version"], seconds=round(time.monotonic() - t0, 1))
        log(f"rollback verified: {target['version']} is ready and serving requests ({time.monotonic() - t0:.1f}s)")
        gh_summary(f"### Rollback to `{target['version']}` succeeded\n\n{report.markdown()}")
        return True
    state["current"] = {**target, "status": "failed", "failed_at": now_iso()}
    store.save(state)
    store.event("rollback_failed", target=target["id"], failed_checks=[c.name for c in report.failures])
    gh_annotation("error", f"Rollback to {target['version']} FAILED verification")
    gh_summary(f"### Rollback to `{target['version']}` FAILED\n\n{report.markdown()}")
    print_container_logs(store.env)
    return False


def cmd_build(args) -> int:
    version = args.version or (ROOT / "VERSION").read_text().strip()
    if not VERSION_RE.match(version):
        raise ReleaseError(f"invalid version {version!r}: expected semver like 1.2.3 or 1.2.3-rc.1")
    sha, dirty = git_identity()
    if dirty and not args.allow_dirty:
        raise ReleaseError(
            "uncommitted changes in app/ or Dockerfile: the image would not match any commit.\n"
            "  commit first, or pass --allow-dirty for a throwaway build (tag gets a -dirty suffix)."
        )
    tag = f"{IMAGE_NAME}:{version}-{sha[:12]}" + ("-dirty" if dirty else "")
    existing = image_inspect(tag)
    if existing and not dirty:
        # Same version + same commit = same content. Never rebuild into an existing
        # tag: tags stay immutable, so a tag always means one exact image.
        log(f"{tag} already exists ({existing['Id'][:19]}); reusing it (tags are immutable)")
        print(tag)
        return EXIT_OK

    build_date = now_iso()
    cmd = [
        engine(),
        "build",
        "--build-arg",
        f"APP_VERSION={version}",
        "--build-arg",
        f"GIT_SHA={sha}",
        "--build-arg",
        f"BUILD_DATE={build_date}",
        "--build-arg",
        f"SOURCE_URL={os.environ.get('SOURCE_URL', 'local')}",
        "-t",
        tag,
    ]
    if engine() == "podman":
        # Podman's default OCI format silently drops HEALTHCHECK. Its layer cache can
        # reuse a build made with other --build-arg values (wrong version), so skip it.
        cmd += ["--format", "docker", "--layers=false"]
    if os.environ.get("BASE_IMAGE"):
        cmd += ["--build-arg", f"BASE_IMAGE={os.environ['BASE_IMAGE']}"]
    cmd.append(".")
    log(f"building {tag} from commit {sha[:12]}{' (DIRTY)' if dirty else ''}")
    run(cmd)
    info = image_inspect(tag)
    labels = image_labels(info or {})
    if labels.get(f"{LABEL_PREFIX}.version") != version or labels.get(f"{LABEL_PREFIX}.revision") != sha:
        run([engine(), "rmi", tag], capture=True, check=False)  # never leave a mislabelled immutable tag behind
        raise ReleaseError(f"built image {tag} does not carry version {version} and commit {sha[:12]}; tag removed")
    log(f"built {tag} -> {info['Id']}")
    print(tag)
    return EXIT_OK


def cmd_deploy(args) -> int:
    store = StateStore(args.env)
    config = Path(args.config)
    validate_config(config)
    image = resolve_image(args.version, args.image)
    state = store.load()
    previous = state.get("current")

    release_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{args.version}"
    snapshot, config_sha = store.snapshot_config(config, release_id)
    release = {
        "id": release_id,
        "version": image["version"],
        "git_sha": image["git_sha"],
        "image_ref": image["ref"],
        "image_id": image["id"],
        "config_source": str(config),
        "config_snapshot": str(snapshot.relative_to(ROOT)) if snapshot.is_relative_to(ROOT) else str(snapshot),
        "config_sha256": config_sha,
        "port": args.port,
        "deployed_at": now_iso(),
        "status": "deploying",
    }

    banner(f"DEPLOY {release['version']} ({release['git_sha'][:12]}) -> env '{args.env}'")
    log(f"image:    {release['image_ref']}  ({release['image_id'][:19]})")
    log(f"config:   {config} (sha256 {config_sha[:12]})")
    log(f"previous: {previous['version'] + ' [' + previous['status'] + ']' if previous else 'none (first deploy)'}")

    state["current"] = release
    store.save(state)
    store.event("deploy_started", release=release_id, version=release["version"], git_sha=release["git_sha"], image=release["image_ref"])

    t0 = time.monotonic()
    report = roll_out(store, release, args.timeout)
    print(report.render(), flush=True)
    elapsed = time.monotonic() - t0
    state = store.load()

    if report.passed:
        release.update(status="healthy", verified_at=now_iso())
        state["current"] = release
        state["known_good"] = (state.get("known_good", []) + [release])[-KNOWN_GOOD_KEEP:]
        store.save(state)
        store.event("deploy_succeeded", release=release_id, version=release["version"], seconds=round(elapsed, 1))
        banner(f"DEPLOYMENT SUCCEEDED: {release['version']} is verified and serving ({elapsed:.1f}s)")
        gh_summary(f"### Deploy `{release['version']}` succeeded\n\n{report.markdown()}")
        return EXIT_OK

    # ---- failure path: report loudly, then recover
    failed = ", ".join(f"{c.name}: {c.detail}" for c in report.failures)
    release.update(status="failed", failed_at=now_iso())
    state["current"] = release
    store.save(state)
    store.event(
        "deploy_failed",
        release=release_id,
        version=release["version"],
        failed_checks=[c.name for c in report.failures],
        seconds=round(elapsed, 1),
    )
    log(f"VERIFICATION FAILED for {release['version']} after {elapsed:.1f}s")
    gh_annotation("error", f"Deploy {release['version']} failed verification - {failed}")
    gh_summary(f"### Deploy `{release['version']}` FAILED\n\n{report.markdown()}")
    print_container_logs(args.env)

    if args.no_rollback:
        banner(f"DEPLOYMENT FAILED: {release['version']} (--no-rollback: environment left on the FAILED release)")
        log("to recover: python3 deploy/release.py rollback --env " + args.env)
        return EXIT_DEPLOY_FAILED

    target = select_rollback_target(store.load())
    if not target:
        banner(f"DEPLOYMENT FAILED: {release['version']} and NO known-good release to restore - ESCALATE")
        return EXIT_NOT_RECOVERED

    if restore(store, target, args.timeout, reason=f"deploy of {release['version']} failed verification"):
        banner(
            f"DEPLOYMENT FAILED: {release['version']} rejected. "
            f"Service restored to {target['version']} (verified). exit {EXIT_DEPLOY_FAILED}"
        )
        return EXIT_DEPLOY_FAILED
    banner(f"DEPLOYMENT FAILED and ROLLBACK FAILED - environment '{args.env}' is UNHEALTHY. ESCALATE. exit {EXIT_NOT_RECOVERED}")
    return EXIT_NOT_RECOVERED


def cmd_rollback(args) -> int:
    store = StateStore(args.env)
    state = store.load()
    target = select_rollback_target(state, args.to)
    if not target:
        wanted = f"version {args.to}" if args.to else "a previous known-good release"
        raise ReleaseError(f"no rollback target: {wanted} not found in known-good history for env '{args.env}'")
    current = state.get("current")
    reason = f"manual rollback from {current['version'] + ' [' + current['status'] + ']' if current else 'nothing'}"
    return EXIT_OK if restore(store, target, args.timeout, reason) else EXIT_NOT_RECOVERED


def cmd_verify(args) -> int:
    store = StateStore(args.env)
    current = store.load().get("current")
    if not current:
        raise ReleaseError(f"nothing deployed in env '{args.env}'")
    log(f"verifying env '{args.env}': expecting {current['version']} ({current['git_sha'][:12]})")
    report = verify_release(
        base_url(current["port"]),
        current["version"],
        current["git_sha"],
        ready_timeout_s=args.timeout,
        pre_checks=[check_container(args.env, current["image_id"])],
        abort_check=lambda: container_abort_reason(args.env),
    )
    print(report.render(), flush=True)
    if report.passed:
        log("VERIFY OK")
        return EXIT_OK
    log("VERIFY FAILED")
    gh_annotation("error", "verification failed: " + ", ".join(c.name for c in report.failures))
    return EXIT_DEPLOY_FAILED


def cmd_status(args) -> int:
    store = StateStore(args.env)
    state = store.load()
    current = state.get("current")
    info = container_info(args.env)
    port = current["port"] if current else args.port
    v_status, v_body, v_err = http_get(f"{base_url(port)}/version")
    r_status, r_body, r_err = http_get(f"{base_url(port)}/health/ready")
    status = {
        "environment": args.env,
        "compose_project": project_name(args.env),
        "recorded_release": current,
        "container": info,
        "image_matches_record": bool(info and current and info["image_id"] == current["image_id"]),
        "live_version": v_body if v_status == 200 else (v_err or f"HTTP {v_status}"),
        "live_readiness": {"http": r_status, "body": r_body} if r_status else r_err,
        "known_good": [f"{r['version']} ({r['git_sha'][:12]}, {r['id']})" for r in state.get("known_good", [])],
    }
    if args.json:
        print(json.dumps(status, indent=2))
        return EXIT_OK

    print(f"Environment        {args.env}  (compose project {project_name(args.env)})")
    if current:
        print(f"Recorded release   {current['version']}  git {current['git_sha'][:12]}  status={current['status'].upper()}")
        print(f"  image            {current['image_ref']}  {current['image_id'][:19]}")
        print(f"  config           {current['config_snapshot']}  sha256 {current['config_sha256'][:12]}")
        print(f"  deployed_at      {current['deployed_at']}")
    else:
        print("Recorded release   none")
    if info:
        match = "yes" if status["image_matches_record"] else "NO - drift!"
        print(
            f"Container          {info['name']} ({info['id']})  {info['status']}  "
            f"restarts={info['restart_count']}  docker-health={info['docker_health']}"
        )
        print(f"  image labels     version={info['label_version']}  revision={str(info['label_revision'])[:12]}  matches record: {match}")
        print(f"  started_at       {info['started_at']}")
    else:
        print("Container          none")
    print(f"Live /version      {json.dumps(status['live_version'])}")
    print(f"Live /health/ready {json.dumps(status['live_readiness'])}")
    print("Known-good         " + (", ".join(status["known_good"]) or "none"))
    return EXIT_OK


def cmd_logs(args) -> int:
    cid = find_container(args.env)
    if not cid:
        raise ReleaseError(f"no container for env '{args.env}'")
    cmd = [engine(), "logs", "--tail", str(args.tail)] + (["--follow"] if args.follow else []) + [cid]
    return subprocess.call(cmd)


def cmd_history(args) -> int:
    store = StateStore(args.env)
    if not store.history_file.exists():
        print("no history")
        return EXIT_OK
    for line in store.history_file.read_text().splitlines()[-args.limit :]:
        e = json.loads(line)
        rest = {k: v for k, v in e.items() if k not in ("ts", "event", "env")}
        print(f"{e['ts']}  {e['event']:<20} {json.dumps(rest)}")
    return EXIT_OK


def cmd_engine(args) -> int:
    print(engine())
    return EXIT_OK


def cmd_destroy(args) -> int:
    remove_container(args.env)
    state_dir = STATE_ROOT / args.env
    if state_dir.exists():
        for p in state_dir.rglob("*"):
            if p.is_file():
                p.chmod(0o644)
        shutil.rmtree(state_dir)
    log(f"environment '{args.env}' destroyed (containers and local release state removed; images kept)")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="release.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def with_env(sp):
        sp.add_argument("--env", default=os.environ.get("DEPLOY_ENV", "local"), help="environment name (default: local)")
        return sp

    b = sub.add_parser("build", help="build an immutable, labelled image")
    b.add_argument("--version", help="semver (default: contents of VERSION)")
    b.add_argument("--allow-dirty", action="store_true", help="allow uncommitted changes (tag gets -dirty)")
    b.set_defaults(func=cmd_build)

    d = with_env(sub.add_parser("deploy", help="deploy a version, verify it, roll back on failure"))
    d.add_argument("--version", required=True)
    d.add_argument("--config", default="config/local.env", help="runtime config file (non-secret)")
    d.add_argument("--image", help="explicit image ref (default: resolve by version label)")
    d.add_argument("--port", type=int, default=DEFAULT_PORT)
    d.add_argument("--timeout", type=float, default=DEFAULT_READY_TIMEOUT, help="readiness timeout in seconds")
    d.add_argument("--no-rollback", action="store_true", help="on failure, leave the failed release running for debugging")
    d.set_defaults(func=cmd_deploy)

    r = with_env(sub.add_parser("rollback", help="restore a known-good release (image + config)"))
    r.add_argument("--to", help="specific known-good version")
    r.add_argument("--timeout", type=float, default=DEFAULT_READY_TIMEOUT)
    r.set_defaults(func=cmd_rollback)

    v = with_env(sub.add_parser("verify", help="verify the currently recorded release"))
    v.add_argument("--timeout", type=float, default=DEFAULT_READY_TIMEOUT)
    v.set_defaults(func=cmd_verify)

    s = with_env(sub.add_parser("status", help="what exactly is running?"))
    s.add_argument("--json", action="store_true")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.set_defaults(func=cmd_status)

    lg = with_env(sub.add_parser("logs", help="container logs"))
    lg.add_argument("--tail", type=int, default=50)
    lg.add_argument("--follow", "-f", action="store_true")
    lg.set_defaults(func=cmd_logs)

    h = with_env(sub.add_parser("history", help="deploy/rollback audit trail"))
    h.add_argument("--limit", type=int, default=20)
    h.set_defaults(func=cmd_history)

    e = sub.add_parser("engine", help="print the container engine in use (docker or podman)")
    e.set_defaults(func=cmd_engine)

    x = with_env(sub.add_parser("destroy", help="remove containers and local state for an env"))
    x.set_defaults(func=cmd_destroy)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ReleaseError as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        gh_annotation("error", str(exc).splitlines()[0])
        return exc.exit_code
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
