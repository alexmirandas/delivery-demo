"""Minimal HTTP service used to demonstrate a trustworthy delivery workflow.

Standard library only: no third-party runtime dependencies to patch or pin.

Endpoints
---------
GET /health/live   200 while the process is alive (never checks dependencies)
GET /health/ready  200 when ready to serve, 503 while starting or when
                   READINESS_FAIL=true (used to simulate a bad release)
GET /version       release identity: version, git revision, build date
GET /work          a trivial successful "business" response

Release identity (APP_VERSION, GIT_SHA, BUILD_DATE) is baked into the image at
build time. Runtime behaviour comes from environment variables supplied by the
deployment (see config/*.env). Secrets are never read from files in the repo.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TRUE_VALUES = {"1", "true", "yes", "on"}


def _env_bool(env: dict, name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in TRUE_VALUES


@dataclass
class Settings:
    version: str = "0.0.0-dev"
    git_sha: str = "unknown"
    build_date: str = "unknown"
    environment: str = "local"
    port: int = 8080
    log_level: str = "INFO"
    readiness_fail: bool = False
    startup_delay_seconds: float = 0.0
    ai_provider_key_configured: bool = False

    @classmethod
    def from_env(cls, env: dict | None = None) -> Settings:
        env = dict(os.environ if env is None else env)
        return cls(
            version=env.get("APP_VERSION", "0.0.0-dev"),
            git_sha=env.get("GIT_SHA", "unknown"),
            build_date=env.get("BUILD_DATE", "unknown"),
            environment=env.get("APP_ENV", "local"),
            port=int(env.get("PORT", "8080")),
            log_level=env.get("LOG_LEVEL", "INFO").upper(),
            readiness_fail=_env_bool(env, "READINESS_FAIL"),
            startup_delay_seconds=float(env.get("STARTUP_DELAY_SECONDS", "0") or 0),
            # Only record *whether* a secret was provided; never log its value.
            ai_provider_key_configured=bool(env.get("AI_PROVIDER_API_KEY")),
        )


class JsonFormatter(logging.Formatter):
    """One JSON object per line, always tagged with the release identity."""

    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self.hostname = socket.gethostname()

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "msg": record.getMessage(),
            "version": self.settings.version,
            "git_sha": self.settings.git_sha,
            "env": self.settings.environment,
            "host": self.hostname,
        }
        extra = getattr(record, "fields", None)
        if extra:
            payload.update(extra)
        return json.dumps(payload, separators=(",", ":"))


@dataclass
class AppState:
    settings: Settings
    started_at: float = field(default_factory=time.monotonic)
    shutting_down: threading.Event = field(default_factory=threading.Event)

    def readiness(self) -> tuple[bool, str]:
        """Return (ready, reason). Pure function of state, easy to test."""
        if self.shutting_down.is_set():
            return False, "shutting down"
        if self.settings.readiness_fail:
            return False, "READINESS_FAIL is enabled"
        remaining = self.settings.startup_delay_seconds - (time.monotonic() - self.started_at)
        if remaining > 0:
            return False, f"warming up ({remaining:.1f}s remaining)"
        return True, "ready"


def make_handler(state: AppState, log: logging.Logger):
    s = state.settings

    class Handler(BaseHTTPRequestHandler):
        server_version = "delivery-demo"
        sys_version = ""

        def _send(self, status: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            # Lets anyone (LB logs, curl -i) see which release answered.
            self.send_header("X-App-Version", s.version)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
            t0 = time.perf_counter()
            path = self.path.split("?", 1)[0]
            status, body = self._route(path)
            self._send(status, body)
            duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            fields = {"method": "GET", "path": path, "status": status, "duration_ms": duration_ms}
            # Probes are noisy: only log them when they are unhappy.
            if path.startswith("/health/"):
                if status != 200:
                    log.warning("probe failed", extra={"fields": {**fields, "reason": body.get("reason")}})
                else:
                    log.debug("probe ok", extra={"fields": fields})
            else:
                log.info("request", extra={"fields": fields})

        def _route(self, path: str) -> tuple[int, dict]:
            if path == "/health/live":
                return 200, {"status": "alive"}
            if path == "/health/ready":
                ready, reason = state.readiness()
                return (200 if ready else 503), {"status": "ready" if ready else "not_ready", "reason": reason}
            if path == "/version":
                return 200, {
                    "version": s.version,
                    "git_sha": s.git_sha,
                    "build_date": s.build_date,
                    "environment": s.environment,
                }
            if path == "/work":
                return 200, {"status": "ok", "result": "work completed", "version": s.version}
            return 404, {"error": "not found", "path": path}

        def log_message(self, fmt: str, *args) -> None:  # silence default stderr logging
            pass

    return Handler


def build_server(settings: Settings, host: str = "0.0.0.0") -> tuple[ThreadingHTTPServer, AppState, logging.Logger]:
    log = logging.getLogger("app")
    log.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(settings))
    log.addHandler(handler)
    log.setLevel(settings.log_level)
    log.propagate = False

    state = AppState(settings=settings)
    httpd = ThreadingHTTPServer((host, settings.port), make_handler(state, log))
    httpd.daemon_threads = True
    return httpd, state, log


def main() -> int:
    settings = Settings.from_env()
    httpd, state, log = build_server(settings)

    def _shutdown(signum, _frame):
        log.info("shutdown requested", extra={"fields": {"signal": signal.Signals(signum).name}})
        state.shutting_down.set()  # readiness goes 503 first so an LB can drain
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    log.info(
        "starting",
        extra={
            "fields": {
                "port": settings.port,
                "build_date": settings.build_date,
                "readiness_fail": settings.readiness_fail,
                "startup_delay_seconds": settings.startup_delay_seconds,
                "ai_provider_key_configured": settings.ai_provider_key_configured,
            }
        },
    )
    if settings.readiness_fail:
        log.warning("READINESS_FAIL is enabled: /health/ready will return 503")
    httpd.serve_forever()
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
