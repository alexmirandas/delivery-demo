import pytest

import release
from release import ReleaseError, select_rollback_target, validate_config


def rel(id_, version, status="healthy"):
    return {"id": id_, "version": version, "status": status}


def test_rollback_after_failed_deploy_targets_last_known_good():
    state = {"current": rel("3", "1.1.0", "failed"), "known_good": [rel("1", "0.9.0"), rel("2", "1.0.0")]}
    assert select_rollback_target(state)["id"] == "2"


def test_manual_rollback_from_healthy_release_goes_to_previous():
    state = {"current": rel("2", "1.0.0"), "known_good": [rel("1", "0.9.0"), rel("2", "1.0.0")]}
    assert select_rollback_target(state)["id"] == "1"


def test_rollback_to_explicit_version():
    state = {"current": rel("3", "1.1.0"), "known_good": [rel("1", "0.9.0"), rel("2", "1.0.0"), rel("3", "1.1.0")]}
    assert select_rollback_target(state, "0.9.0")["id"] == "1"
    assert select_rollback_target(state, "5.0.0") is None


def test_no_known_good_means_no_target():
    assert select_rollback_target({"current": rel("1", "1.0.0", "failed"), "known_good": []}) is None


def test_config_with_secret_is_rejected(tmp_path):
    cfg = tmp_path / "bad.env"
    cfg.write_text("APP_ENV=prod\nAI_PROVIDER_API_KEY=sk-live-123\n")
    with pytest.raises(ReleaseError, match="looks like a secret"):
        validate_config(cfg)


def test_repo_configs_are_valid():
    for name in ("local.env", "release-b-broken.env"):
        validate_config(release.ROOT / "config" / name)


def test_malformed_config_is_rejected(tmp_path):
    cfg = tmp_path / "bad.env"
    cfg.write_text("JUST_A_WORD\n")
    with pytest.raises(ReleaseError, match="expected KEY=VALUE"):
        validate_config(cfg)


@pytest.mark.parametrize("v,ok", [("1.0.0", True), ("1.2.3-rc.1", True), ("latest", False), ("1.0", False)])
def test_version_format(v, ok):
    assert bool(release.VERSION_RE.match(v)) is ok


def test_log_summary_keeps_cause_visible_under_probe_noise():
    import json

    start = {"ts": "2026-01-01T00:00:00.000+00:00", "level": "INFO", "msg": "starting", "version": "1.1.0", "readiness_fail": True}
    probe = {"level": "WARNING", "msg": "probe failed", "version": "1.1.0", "path": "/health/ready", "status": 503, "reason": "X"}
    work = {"level": "INFO", "msg": "request", "version": "1.1.0", "path": "/work", "status": 200}
    lines = [json.dumps(start)]
    for i in range(200):
        ts = f"2026-01-01T00:00:{i % 60:02d}.000+00:00"
        lines += [json.dumps({**probe, "ts": ts}), json.dumps({**work, "ts": ts})]
    lines.append("not json at all")

    out = release.summarize_logs(lines)
    text = "\n".join(out)
    assert len(out) == 4  # starting, probe failed, request, raw line
    assert '"readiness_fail": true' in text  # the cause survives
    assert " 200x  WARNING" in text and "reason='X'" in text


@pytest.fixture
def fake_engines(monkeypatch):
    """Pretend only the given commands are installed."""
    monkeypatch.delenv("CONTAINER_ENGINE", raising=False)

    def _set(*installed, docker_version="Docker version 28.0.0"):
        release.engine.cache_clear()
        monkeypatch.setattr(release.shutil, "which", lambda name: f"/usr/bin/{name}" if name in installed else None)
        monkeypatch.setattr(release, "run", lambda *a, **k: release.subprocess.CompletedProcess(a, 0, docker_version, ""))

    yield _set
    release.engine.cache_clear()


@pytest.mark.parametrize("installed,expected", [(("docker",), "docker"), (("podman",), "podman"), (("docker", "podman"), "docker")])
def test_engine_detection(fake_engines, installed, expected):
    fake_engines(*installed)
    assert release.engine() == expected


def test_podman_docker_shim_is_treated_as_podman(fake_engines):
    fake_engines("docker", "podman", docker_version="podman version 5.8.9")
    assert release.engine() == "podman"


def test_engine_override_and_errors(fake_engines, monkeypatch):
    fake_engines()
    with pytest.raises(ReleaseError, match="no container engine"):
        release.engine()
    fake_engines("docker", "podman")
    monkeypatch.setenv("CONTAINER_ENGINE", "podman")
    assert release.engine() == "podman"
    release.engine.cache_clear()
    monkeypatch.setenv("CONTAINER_ENGINE", "rkt")
    with pytest.raises(ReleaseError, match="must be"):
        release.engine()


def test_podman_flags_match_compose_hardening():
    cmd = release.podman_run_cmd("t", {"config_snapshot": "config/local.env", "port": 9000, "image_ref": "localhost/x:1"})
    compose = release.COMPOSE_FILE.read_text()
    for setting, flag in {
        "read_only: true": "--read-only",
        "- ALL": "--cap-drop=ALL",
        "no-new-privileges:true": "--security-opt=no-new-privileges",
        "- /tmp": "--tmpfs=/tmp",
        "restart: unless-stopped": "--restart=unless-stopped",
        "stop_grace_period: 10s": "--stop-timeout=10",
        'max-size: "10m"': "--log-opt=max-size=10m",
    }.items():
        assert setting in compose and flag in cmd
    assert "--publish=9000:8080" in cmd and cmd[-1] == "localhost/x:1"
    assert not any(a.startswith("--env=AI_PROVIDER_API_KEY=") for a in cmd)
