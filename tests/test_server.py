import time

from app.server import Settings
from verify import http_get


def test_all_endpoints_healthy(run_server):
    url, _ = run_server()
    assert http_get(f"{url}/health/live")[0] == 200
    assert http_get(f"{url}/health/ready")[0] == 200
    status, body, _ = http_get(f"{url}/version")
    assert status == 200
    assert body["version"] == "1.2.3" and body["git_sha"] == "abc123def456"
    status, body, _ = http_get(f"{url}/work")
    assert status == 200 and body["status"] == "ok" and body["version"] == "1.2.3"


def test_readiness_fail_keeps_process_alive(run_server):
    url, _ = run_server(readiness_fail=True)
    status, body, _ = http_get(f"{url}/health/ready")
    assert status == 503
    assert "READINESS_FAIL" in body["reason"]
    # Process is alive and still answers: this is exactly why "container started"
    # (or even "liveness OK") is not a release success signal.
    assert http_get(f"{url}/health/live")[0] == 200


def test_not_ready_during_startup_delay(run_server):
    url, _ = run_server(startup_delay_seconds=0.6)
    assert http_get(f"{url}/health/ready")[0] == 503
    time.sleep(0.8)
    assert http_get(f"{url}/health/ready")[0] == 200


def test_not_ready_while_shutting_down(run_server):
    url, state = run_server()
    state.shutting_down.set()
    assert http_get(f"{url}/health/ready")[0] == 503
    assert http_get(f"{url}/health/live")[0] == 200


def test_unknown_path_404(run_server):
    url, _ = run_server()
    assert http_get(f"{url}/nope")[0] == 404


def test_version_header_on_every_response(run_server):
    import urllib.request

    url, _ = run_server()
    with urllib.request.urlopen(f"{url}/work") as r:
        assert r.headers["X-App-Version"] == "1.2.3"


def test_settings_from_env_parses_flags_and_hides_secret():
    s = Settings.from_env({"APP_VERSION": "2.0.0", "READINESS_FAIL": "TRUE", "STARTUP_DELAY_SECONDS": "1.5", "AI_PROVIDER_API_KEY": "sk-x"})
    assert s.version == "2.0.0"
    assert s.readiness_fail is True
    assert s.startup_delay_seconds == 1.5
    assert s.ai_provider_key_configured is True
    assert "sk-x" not in repr(s)
    assert Settings.from_env({}).readiness_fail is False
