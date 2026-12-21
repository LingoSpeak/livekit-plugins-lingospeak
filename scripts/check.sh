#!/usr/bin/env bash
# Local check for this repository: the version surfaces agree, the Python
# type check and test suite pass (per DEVELOPMENT.md beside the Python
# README), and the offline quality gate runs for the plugins surface.
# The Node release legs stay in RELEASE.md and are not run here.
#
# The quality gate is the evaluation repository's offline gate for this
# surface:
#
#   lingospeak-eval gate offline --repo plugins --repo-root <this repo>
#
# It renders the pinned corpus clip through this package at a candidate
# ref and a baseline ref and fails on any metric worse beyond its band.
# Required environment (names only; values are never printed):
# LINGOSPEAK_AVATAR_CORPUS, LINGOSPEAK_AVATAR_PACKAGE,
# LINGOSPEAK_AVATAR_ENCODER_RESOURCE, LINGOSPEAK_RUNTIME_ROOT, and the
# scoring environment the evaluation gate names in its own preflight.
# Overrides: LINGOSPEAK_EVAL_ROOT (default: the sibling evaluation
# checkout), LINGOSPEAK_EVAL_PYTHON, LSW_G1_CANDIDATE_REF (default HEAD),
# LSW_G1_BASELINE_REF (default origin/main), LSW_G1_WORK_DIR (default
# gate-work/ in this repo). Extra arguments are forwarded to the gate.
# The gate renders committed refs, so commit before running it.
#
# Missing corpus, environment, or tooling fails closed in preflight,
# naming each missing item, before any render runs.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
if [ -x /opt/homebrew/bin/uv ]; then
  PATH="/opt/homebrew/bin:$PATH"
fi

echo "==> version surfaces agree"
python3 scripts/sync_version.py --check

echo "==> Python type check and tests"
if [ ! -x .venv/bin/python ]; then
  echo "check: blocked: .venv/bin/python missing; create the environment per DEVELOPMENT.md beside the Python README" >&2
  exit 3
fi
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/

echo "==> offline quality gate preflight: pinned corpus"
EVAL_ROOT="${LINGOSPEAK_EVAL_ROOT:-$REPO_ROOT/../lingospeak-eval}"
if [ ! -d "$EVAL_ROOT/scenarios/avatar-quality" ]; then
  echo "check: G1 blocked: evaluation checkout not found at $EVAL_ROOT; set LINGOSPEAK_EVAL_ROOT to a current evaluation checkout" >&2
  exit 3
fi
EVAL_PYTHON="${LINGOSPEAK_EVAL_PYTHON:-}"
if [ -z "$EVAL_PYTHON" ]; then
  if [ -x "$EVAL_ROOT/.venv/bin/python" ]; then
    EVAL_PYTHON="$EVAL_ROOT/.venv/bin/python"
  else
    echo "check: G1 blocked: no python in the evaluation checkout at $EVAL_ROOT/.venv/bin/python; create the evaluation environment or set LINGOSPEAK_EVAL_PYTHON" >&2
    exit 3
  fi
fi
corpus_status=0
"$EVAL_PYTHON" "$EVAL_ROOT/scenarios/avatar-quality/build.py" --check || corpus_status=$?
if [ "$corpus_status" -ne 0 ]; then
  echo "check: G1 preflight failed: pinned corpus incomplete or unconfigured (exit $corpus_status); no render was run" >&2
  exit "$corpus_status"
fi

echo "==> offline quality gate: plugins surface"
if ! command -v uv >/dev/null 2>&1; then
  echo "check: G1 blocked: uv not found on PATH; the gate runs from the evaluation checkout with uv" >&2
  exit 3
fi
uv run --project "$EVAL_ROOT" --frozen --extra gate --extra syncnet \
  python -m lingospeak_eval gate offline --repo plugins \
  --repo-root "$REPO_ROOT" \
  --candidate-ref "${LSW_G1_CANDIDATE_REF:-HEAD}" \
  --baseline-ref "${LSW_G1_BASELINE_REF:-origin/main}" \
  --work-dir "${LSW_G1_WORK_DIR:-$REPO_ROOT/gate-work}" \
  "$@"

echo "check.sh: all checks passed"
