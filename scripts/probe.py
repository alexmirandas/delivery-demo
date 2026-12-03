#!/usr/bin/env python3
"""Traffic probe: measures what a client experiences during a deploy.

Polls /work and /health/ready every --interval seconds, prints each change in
(version, /work status, readiness), and on exit (SIGTERM/SIGINT or --duration)
prints two numbers:

  hard_down      /work refused or failed: a real client would see errors
  not_ready      something answered /work, but it was not a READY release.
                 Locally nothing gates traffic on readiness (no load balancer),
                 so a bad release can answer requests during its verification
                 window. In production the LB would not route to it.

    python3 scripts/probe.py --url http://127.0.0.1:8080 --interval 0.25
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

stop = False


def get(url: str):
    try:
        with urllib.request.urlopen(url, timeout=1) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return None, None


class Window:
    """Tracks contiguous periods in which a condition holds."""

    def __init__(self):
        self.start = None
        self.spans: list[float] = []

    def update(self, active: bool, now: float) -> None:
        if active and self.start is None:
            self.start = now
        elif not active and self.start is not None:
            self.spans.append(now - self.start)
            self.start = None

    def close(self, now: float) -> None:
        self.update(False, now)

    def describe(self) -> str:
        if not self.spans:
            return "none"
        return f"{len(self.spans)}x, longest {max(self.spans):.1f}s, total {sum(self.spans):.1f}s"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--interval", type=float, default=0.25)
    ap.add_argument("--duration", type=float, default=0, help="seconds; 0 = until signalled")
    a = ap.parse_args()

    def _stop(*_):
        global stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    start = time.monotonic()
    samples = 0
    hard_down, not_ready = Window(), Window()
    last_key = None

    while not stop and (a.duration == 0 or time.monotonic() - start < a.duration):
        t = time.monotonic()
        w_status, w_body = get(f"{a.url}/work")
        r_status, _ = get(f"{a.url}/health/ready")
        version = (w_body or {}).get("version", "-")
        samples += 1
        hard_down.update(w_status != 200, t)
        not_ready.update(w_status == 200 and r_status != 200, t)

        key = (version, w_status, r_status)
        if key != last_key:
            ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            print(f"[probe {ts}] version={version:<8} /work={w_status or 'conn-err'}  /health/ready={r_status or 'conn-err'}", flush=True)
            last_key = key
        time.sleep(max(0.0, a.interval - (time.monotonic() - t)))

    now = time.monotonic()
    hard_down.close(now)
    not_ready.close(now)
    print(f"[probe summary] samples={samples} over {now - start:.1f}s", flush=True)
    print(f"[probe summary] hard_down (client errors):           {hard_down.describe()}", flush=True)
    print(f"[probe summary] served by a NOT-ready release:       {not_ready.describe()}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
