"""Post-deployment verification: "did this release actually work?"

Pure HTTP checks with no Docker dependency, so they are unit-testable and
reusable against any environment URL (local, CI runner, or a real stage).

A release passes only if ALL of these hold:
  1. it becomes ready (/health/ready == 200) within a bounded time,
  2. it reports the expected version AND source revision (/version),
  3. its functional endpoint answers successfully (/work).
A container that merely starts proves none of these.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field

PASS, FAIL, SKIP = "pass", "fail", "skip"
ICONS = {PASS: "PASS", FAIL: "FAIL", SKIP: "SKIP"}


@dataclass
class Check:
    name: str
    status: str
    detail: str
    duration_s: float = 0.0


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.status == PASS for c in self.checks)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status == FAIL]

    def render(self) -> str:
        width = max((len(c.name) for c in self.checks), default=10)
        lines = []
        for c in self.checks:
            lines.append(f"  [{ICONS[c.status]}] {c.name.ljust(width)}  {c.detail}")
        return "\n".join(lines)

    def markdown(self) -> str:
        rows = ["| Check | Result | Detail |", "|---|---|---|"]
        for c in self.checks:
            detail = c.detail.replace("|", "\\|")
            rows.append(f"| {c.name} | {ICONS[c.status]} | {detail} |")
        return "\n".join(rows)


def http_get(url: str, timeout: float = 2.0) -> tuple[int | None, dict | None, str | None]:
    """GET a JSON endpoint. Returns (status, json_body, error). Never raises."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, _parse(resp.read()), None
    except urllib.error.HTTPError as exc:  # non-2xx still has a useful body
        return exc.code, _parse(exc.read()), None
    except Exception as exc:  # connection refused, reset, timeout...
        return None, None, f"{type(exc).__name__}: {exc}"


def _parse(raw: bytes) -> dict | None:
    try:
        return json.loads(raw.decode() or "null")
    except ValueError:
        return {"raw": raw[:200].decode(errors="replace")}


def wait_for_ready(
    base_url: str,
    timeout_s: float,
    interval_s: float = 0.5,
    abort_check: Callable[[], str | None] | None = None,
) -> Check:
    """Poll readiness until 200 or the deadline. Always bounded.

    abort_check lets the caller fail fast (e.g. the container exited) instead
    of waiting out the whole timeout.
    """
    start = time.monotonic()
    deadline = start + timeout_s
    attempts = 0
    last = "no response yet"
    while True:
        attempts += 1
        status, body, err = http_get(f"{base_url}/health/ready", timeout=min(2.0, timeout_s))
        elapsed = time.monotonic() - start
        if status == 200:
            return Check("readiness", PASS, f"HTTP 200 after {elapsed:.1f}s ({attempts} attempts)", elapsed)
        last = err if err else f"HTTP {status} {json.dumps(body)}"
        if abort_check:
            reason = abort_check()
            if reason:
                return Check("readiness", FAIL, f"aborted after {elapsed:.1f}s: {reason}; last response: {last}", elapsed)
        if time.monotonic() >= deadline:
            return Check(
                "readiness",
                FAIL,
                f"not ready within {timeout_s:.0f}s timeout ({attempts} attempts); last response: {last}",
                elapsed,
            )
        time.sleep(interval_s)


def check_version(base_url: str, expected_version: str, expected_sha: str | None) -> Check:
    t0 = time.monotonic()
    status, body, err = http_get(f"{base_url}/version")
    dt = time.monotonic() - t0
    if err or status != 200 or not isinstance(body, dict):
        return Check("version", FAIL, f"could not read /version: {err or f'HTTP {status}'}", dt)
    got_v, got_sha = body.get("version"), body.get("git_sha")
    problems = []
    if got_v != expected_version:
        problems.append(f"version {got_v!r} != expected {expected_version!r}")
    if expected_sha and got_sha != expected_sha:
        problems.append(f"git_sha {got_sha!r} != expected {expected_sha!r}")
    if problems:
        return Check("version", FAIL, "; ".join(problems), dt)
    return Check("version", PASS, f"{got_v} @ {str(got_sha)[:12]}", dt)


def check_work(base_url: str, expected_version: str | None = None) -> Check:
    t0 = time.monotonic()
    status, body, err = http_get(f"{base_url}/work")
    dt = time.monotonic() - t0
    if err:
        return Check("functional /work", FAIL, err, dt)
    if status != 200 or not isinstance(body, dict) or body.get("status") != "ok":
        return Check("functional /work", FAIL, f"HTTP {status} {json.dumps(body)}", dt)
    if expected_version and body.get("version") != expected_version:
        return Check("functional /work", FAIL, f"served by {body.get('version')!r}, expected {expected_version!r}", dt)
    return Check("functional /work", PASS, f"HTTP 200 in {dt * 1000:.0f}ms", dt)


def verify_release(
    base_url: str,
    expected_version: str,
    expected_sha: str | None,
    ready_timeout_s: float,
    pre_checks: list[Check] | None = None,
    abort_check: Callable[[], str | None] | None = None,
) -> Report:
    """Run every check, even after a failure: the extra signal is what makes a
    failed release quick to diagnose (e.g. "serves /work but never ready")."""
    report = Report(list(pre_checks or []))
    report.checks.append(wait_for_ready(base_url, ready_timeout_s, abort_check=abort_check))
    report.checks.append(check_version(base_url, expected_version, expected_sha))
    report.checks.append(check_work(base_url, expected_version))
    return report
