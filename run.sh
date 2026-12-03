#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
PY="${PY:-python3}"
VERSION="${VERSION:-$(cat VERSION)}"
CONFIG="${CONFIG:-config/local.env}"
ENV="${ENV:-local}"

release() { "$PY" deploy/release.py "$@"; }

usage() {
  cat <<HELP
Usage: [VERSION=x] [CONFIG=path] [ENV=name] [PY=python] ./run.sh <command>

  help       Show available commands
  dev-setup  Install dev tools (pytest, ruff) into the current Python env
  lint       Static checks
  test       Unit tests (no containers needed)
  check      Lint + tests
  build      Build immutable image for VERSION
  deploy     Deploy VERSION with CONFIG to ENV (verifies, auto-rollback on failure)
  verify     Re-verify what is running in ENV
  status     Show exactly what is running in ENV
  rollback   Restore previous known-good release in ENV
  logs       Tail container logs for ENV
  history    Deploy/rollback audit trail for ENV
  demo       Full A -> bad B -> detect -> rollback -> verify demonstration
  destroy    Remove ENV containers and local state
  clean      Destroy local + demo envs

  CONTAINER_ENGINE=docker|podman overrides engine auto-detection.
  Variables: VERSION=$VERSION CONFIG=$CONFIG ENV=$ENV
HELP
}

lint() {
  "$PY" -m ruff check .
  "$PY" -m ruff format --check .
}
unit_tests() { "$PY" -m pytest -q; }

if [[ $# -gt 1 ]]; then
  echo "error: unexpected argument '$2'; set variables before the command: VERSION=1.0.0 ./run.sh $1" >&2
  exit 2
fi

case "${1:-help}" in
  help|-h|--help) usage ;;
  dev-setup) "$PY" -m pip install -r requirements-dev.txt ;;
  lint)      lint ;;
  test)      unit_tests ;;
  check)     lint; unit_tests ;;
  build)     release build --version "$VERSION" ;;
  deploy)    release deploy --env "$ENV" --version "$VERSION" --config "$CONFIG" ;;
  verify|status|rollback|history|destroy) release "$1" --env "$ENV" ;;
  logs)      release logs --env "$ENV" --tail 50 ;;
  demo)      ./scripts/demo.sh ;;
  clean)     release destroy --env local; release destroy --env demo ;;
  *) echo "error: unknown command '$1'" >&2; usage >&2; exit 2 ;;
esac
