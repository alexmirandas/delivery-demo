#!/usr/bin/env bash
# End-to-end bad-release demonstration. Used locally (`./run.sh demo`) and in CI.
#
#   1. deploy version A (1.0.0)                -> expect exit 0
#   2. deploy version B (1.1.0), readiness off -> expect exit 1 + automatic rollback to A
#   3. status shows A running                  -> evidence of "what are we running?"
#   4. independent verify + functional request -> expect exit 0
#   5. (manual path) deploy B with --no-rollback, then `release.py rollback` -> exit 1, then 0
#
# Every step asserts its exit code; the script fails if the workflow lies.
# Full output is written to evidence/demo-output.txt.
set -uo pipefail

cd "$(dirname "$0")/.."
ENV_NAME="${DEPLOY_ENV:-demo}"
PORT="${DEPLOY_PORT:-8080}"
VERSION_A="${VERSION_A:-1.0.0}"
VERSION_B="${VERSION_B:-1.1.0}"
EVIDENCE_DIR="${EVIDENCE_DIR:-evidence}"
R="python3 deploy/release.py"
ENGINE="$($R engine)" || exit 2   # docker or podman
export DEPLOY_ENV="$ENV_NAME" DEPLOY_PORT="$PORT"

mkdir -p "$EVIDENCE_DIR"
exec > >(tee "$EVIDENCE_DIR/demo-output.txt") 2>&1

FAILURES=0
step() { printf '\n\n########## %s ##########\n$ %s\n' "$1" "$2"; }
expect() { # expect <wanted-exit> <actual-exit> <what>
  if [[ "$2" -eq "$1" ]]; then echo ">>> OK: $3 exited $2 (expected $1)";
  else echo ">>> UNEXPECTED: $3 exited $2 (expected $1)"; FAILURES=$((FAILURES+1)); fi
}

echo "Demo started $(date -u +%FT%TZ) on $(hostname); git $(git rev-parse --short=12 HEAD)"

step "0. Reset environment '$ENV_NAME'" "$R destroy"
$R destroy

step "1. Build immutable images for A and B" "$R build --version $VERSION_A && $R build --version $VERSION_B"
$R build --version "$VERSION_A" || { echo ">>> build $VERSION_A failed - aborting demo"; exit 1; }
$R build --version "$VERSION_B" || { echo ">>> build $VERSION_B failed - aborting demo"; exit 1; }
"$ENGINE" images --filter "label=org.opencontainers.image.title=delivery-demo" \
  --format '{{.Repository}}:{{.Tag}}  {{.ID}}  {{.CreatedSince}}'

step "2. Deploy version A ($VERSION_A) with a good config" "$R deploy --version $VERSION_A --config config/local.env"
$R deploy --version "$VERSION_A" --config config/local.env; expect 0 $? "deploy $VERSION_A"

# Measure what a client would see from here on.
python3 scripts/probe.py --url "http://127.0.0.1:$PORT" --interval 0.25 > "$EVIDENCE_DIR/probe-output.txt" 2>&1 &
PROBE_PID=$!
sleep 1

step "3. Deploy version B ($VERSION_B) whose readiness fails -> detect, report, auto-rollback" \
     "$R deploy --version $VERSION_B --config config/release-b-broken.env"
$R deploy --version "$VERSION_B" --config config/release-b-broken.env
RC=$?; expect 1 $RC "deploy $VERSION_B (bad release must fail even though rollback succeeds)"

sleep 1
kill -TERM "$PROBE_PID" 2>/dev/null; wait "$PROBE_PID" 2>/dev/null

step "4. What exactly are we running now?" "$R status"
$R status
CURRENT=$(curl -fsS "http://127.0.0.1:$PORT/version" | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')
[[ "$CURRENT" == "$VERSION_A" ]] && echo ">>> OK: live version is $CURRENT" || { echo ">>> UNEXPECTED: live version is $CURRENT"; FAILURES=$((FAILURES+1)); }

step "5. Independently verify the restored release and make a functional request" "$R verify && curl -i /work"
$R verify; expect 0 $? "verify after rollback"
curl -fsS -i "http://127.0.0.1:$PORT/work"; RC=$?; echo
expect 0 $RC "curl /work"

step "6. Client-side view of the failed deploy + rollback (probe)" "cat $EVIDENCE_DIR/probe-output.txt"
cat "$EVIDENCE_DIR/probe-output.txt"

step "7. Manual recovery path: deploy B with --no-rollback, then explicit rollback" \
     "$R deploy --version $VERSION_B --config config/release-b-broken.env --no-rollback --timeout 8; $R rollback"
$R deploy --version "$VERSION_B" --config config/release-b-broken.env --no-rollback --timeout 8
expect 1 $? "deploy $VERSION_B --no-rollback"
$R status
$R rollback; expect 0 $? "explicit rollback"

step "8. Audit trail" "$R history"
$R history

step "9. Application logs (JSON, tagged with version)" "$R logs --tail 8"
$R logs --tail 8

echo
if [[ $FAILURES -eq 0 ]]; then
  echo "DEMO PASSED: every step behaved as expected. Evidence: $EVIDENCE_DIR/demo-output.txt"
  exit 0
fi
echo "DEMO FAILED: $FAILURES unexpected result(s)"
exit 1
