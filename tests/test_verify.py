import time

from verify import FAIL, PASS, verify_release, wait_for_ready


def test_good_release_passes_all_checks(run_server):
    url, _ = run_server()
    report = verify_release(url, "1.2.3", "abc123def456", ready_timeout_s=2)
    assert report.passed, report.render()
    assert [c.name for c in report.checks] == ["readiness", "version", "functional /work"]


def test_bad_readiness_fails_within_bounded_time(run_server):
    url, _ = run_server(readiness_fail=True)
    t0 = time.monotonic()
    report = verify_release(url, "1.2.3", "abc123def456", ready_timeout_s=1.0)
    elapsed = time.monotonic() - t0
    assert not report.passed
    assert report.checks[0].status == FAIL and "not ready within" in report.checks[0].detail
    assert "503" in report.checks[0].detail  # last response is reported, not swallowed
    assert elapsed < 4, "verification must be bounded by the timeout"
    # Other checks still run: "serves /work but never ready" is useful diagnosis.
    assert report.checks[1].status == PASS
    assert report.checks[2].status == PASS


def test_wrong_version_fails(run_server):
    url, _ = run_server()
    report = verify_release(url, "9.9.9", "abc123def456", ready_timeout_s=1)
    assert not report.passed
    assert "version '1.2.3' != expected '9.9.9'" in report.checks[1].detail


def test_wrong_git_sha_fails(run_server):
    url, _ = run_server()
    report = verify_release(url, "1.2.3", "000000000000", ready_timeout_s=1)
    assert not report.passed
    assert [c.name for c in report.failures] == ["version"]
    assert "git_sha 'abc123def456' != expected '000000000000'" in report.checks[1].detail


def test_nothing_listening_fails_cleanly():
    check = wait_for_ready("http://127.0.0.1:9", timeout_s=0.5, interval_s=0.1)
    assert check.status == FAIL
    assert "ConnectionRefusedError" in check.detail or "URLError" in check.detail


def test_abort_check_fails_fast(run_server):
    url, _ = run_server(readiness_fail=True)
    t0 = time.monotonic()
    check = wait_for_ready(url, timeout_s=30, abort_check=lambda: "container is exited")
    assert check.status == FAIL and "container is exited" in check.detail
    assert time.monotonic() - t0 < 3
