# Written Walkthrough (~5 min read)

All output below is copied from [`evidence/demo-output.txt`](../evidence/demo-output.txt)
and [`evidence/probe-output.txt`](../evidence/probe-output.txt), produced by one run of
`./scripts/demo.sh` on a fresh clone at commit `4b95a68406f1`. Docker build lines are
omitted here for brevity.

## 1. Version A deploys, and "success" means more than "started"

```
  DEPLOY 1.0.0 (4b95a68406f1) -> env 'demo'
[release 21:09:17] previous: none (first deploy)
  [PASS] container         9ab271be1615 running image sha256:0b9d455ff9ad
  [PASS] readiness         HTTP 200 after 2.8s (6 attempts)
  [PASS] version           1.0.0 @ 4b95a68406f1
  [PASS] functional /work  HTTP 200 in 2ms
  DEPLOYMENT SUCCEEDED: 1.0.0 is verified and serving (3.2s)
>>> OK: deploy 1.0.0 exited 0 (expected 0)
```

The tool says `container started in 0.5s - that is NOT success yet` before verifying. The
2.8 s readiness time is the configured warm-up (`STARTUP_DELAY_SECONDS=2`).

## 2. Version B: the process is alive, but the release is bad

```
  DEPLOY 1.1.0 (4b95a68406f1) -> env 'demo'
  [PASS] container         e4972efbecee running image sha256:63962c590e41
  [FAIL] readiness         not ready within 20s timeout (37 attempts); last response: HTTP 503 {"status": "not_ready", "reason": "READINESS_FAIL is enabled"}
  [PASS] version           1.1.0 @ 4b95a68406f1
  [PASS] functional /work  HTTP 200 in 1ms
[release 21:09:42] VERIFICATION FAILED for 1.1.0 after 21.0s

--- log summary for container e4972efbecee (200 lines, repeats grouped) ---
  03:09:22.525    1x  INFO     v1.1.0  starting  {"readiness_fail": true, ...}
  03:09:22.525    1x  WARNING  v1.1.0  READINESS_FAIL is enabled: /health/ready will return 503
  ... 116x  WARNING  v1.1.0  probe failed  GET /health/ready -> 503  reason='READINESS_FAIL is enabled'
```

An engineer can see why the release failed without opening any code:

- The failing check is named, with its bounded timeout and the last response body.
- The other checks passed, so this is not a crash or a wrong build. Something told the
  release not to become ready.
- The log summary's first line shows the config that caused it.

## 3. Recovery to A, with A's own config, and still an honest exit code

```
  ROLLBACK -> 1.0.0 (4b95a68406f1)
[release 21:09:42] reason: deploy of 1.1.0 failed verification
  [PASS] container         c351fca5cd93 running image sha256:0b9d455ff9ad
  [PASS] readiness         HTTP 200 after 2.8s (6 attempts)
  [PASS] version           1.0.0 @ 4b95a68406f1
  [PASS] functional /work  HTTP 200 in 1ms
[release 21:09:46] rollback verified: 1.0.0 is ready and serving requests (3.6s)
  DEPLOYMENT FAILED: 1.1.0 rejected. Service restored to 1.0.0 (verified). exit 1
>>> OK: deploy 1.1.0 (bad release must fail even though rollback succeeds) exited 1 (expected 1)
```

The restored container runs image `sha256:0b9d455ff9ad`, byte-identical to step 1. Its
config came from the snapshot taken when A was deployed, not from `config/*.env`.

## 4. "What exactly are we running?" and independent verification

```
Recorded release   1.0.0  git 4b95a68406f1  status=HEALTHY
  image            delivery-demo:1.0.0-4b95a68406f1  sha256:0b9d455ff9ad
  config           .releases/demo/configs/20261203T030917Z-1.0.0.env  sha256 032ce97fe509
  image labels     version=1.0.0  revision=4b95a68406f1  matches record: yes
Live /version      {"version": "1.0.0", "git_sha": "4b95a68406f17f8acd460a9000b1a850dfa2ef30", ...}
Live /health/ready {"http": 200, "body": {"status": "ready", "reason": "ready"}}

$ release.py verify            -> 4x PASS, VERIFY OK, exit 0
$ curl -i /work                -> HTTP/1.0 200 OK, X-App-Version: 1.0.0
{"status": "ok", "result": "work completed", "version": "1.0.0"}
```

## 5. What a client actually experienced

```
[probe 21:09:20.366] version=1.0.0    /work=200  /health/ready=200
[probe 21:09:21.871] version=-        /work=conn-err  /health/ready=conn-err
[probe 21:09:22.606] version=1.1.0    /work=200  /health/ready=503
[probe 21:09:42.892] version=-        /work=conn-err  /health/ready=conn-err
[probe 21:09:43.872] version=1.0.0    /work=200  /health/ready=503
[probe 21:09:45.873] version=1.0.0    /work=200  /health/ready=200
[probe summary] hard_down (client errors):           2x, longest 1.0s, total 1.8s
[probe summary] served by a NOT-ready release:       2x, longest 20.3s, total 22.3s
```

The honest reading:

- Clients saw **1.8 s of hard errors** across the two container swaps.
- For **about 20 s**, the unready B answered requests, because a local Compose setup has
  nothing that gates traffic on readiness.
- In production the load balancer health check would keep traffic on the old tasks during
  a rolling deploy (see DESIGN.md).

## 6. The manual path also works

`deploy ... --no-rollback` exits 1 and leaves B running. `status` then shows
`status=FAILED` while Docker reports `docker-health=healthy`, which demonstrates that a
container health check is not a release verdict. `release.py rollback` restores and
verifies A, and exits 0.

## Most important trade-off

**Automatic rollback with a non-zero exit, versus leaving the failure for a human.** With a
single replica, a failed verification means users are already affected, so waiting for a
human only extends the outage. The deploy still fails loudly (exit 1, CI annotation, job
summary), so nobody mistakes "recovered" for "released". The cost is that the broken
release is gone when someone looks at it later. `--no-rollback` and the grouped log summary
in the deploy output cover that.

## How the AI-generated work was validated

Mostly by running it, not by reading it:

- The demo asserts every exit code.
- Edge paths were exercised by hand.
- The probe measures real client impact.
- Hardening was checked from inside the container.
- A fake secret was traced through logs, state and image history.

Running it found four real issues that review alone had missed (listed in the README's
AI-usage section). The most instructive: the failure log tail lost the line that explained
the failure under probe noise.
