#!/usr/bin/env bash
# Offline quality gate (G1) for this repo. The eval-side gate renders the
# standard corpus clip through this package at the candidate ref and at
# the baseline ref, scores both, and fails on any metric worse beyond its
# band, any blocked required arm, or a ghosting regression.
#
# Wired as the final step of scripts/check.sh; run it directly to run only
# the gate:
#
#   scripts/g1-gate.sh [extra gate arguments...]
#
# Extra arguments are appended after the defaults below, so e.g.
# `--corpus-id <id>` overrides the rendered clip. Target and build
# directories are not accepted here: the gate derives a separate
# worktree (and, for the helper it builds, a separate cargo target
# directory) per ref from the single --work-dir root, and records the
# helper hashes in its report. Passing a shared or per-side target
# directory, or a second --work-dir, fails preflight instead of letting
# one side's build be reused for the other.
#
# Fail-closed preflight (exit 2, every missing item named, before any
# render):
#   1. the eval checkout (LINGOSPEAK_EVAL_ROOT, else the sibling
#      lingospeak-eval checkout beside this repo's main checkout) and its
#      generation 2 corpus manifest (manifest-v2.json; there is no
#      fallback to the generation 1 manifest);
#   2. LINGOSPEAK_AVATAR_CORPUS set, with every clip in that manifest
#      present under it; the eval corpus checker then verifies every
#      clip's bytes against its manifest pin (the gate re-checks the
#      rendered clip the same way), run through a python with numpy
#      (the eval checkout's .venv python when present, else python3);
#   3. an eval binary providing `gate offline`: LINGOSPEAK_EVAL_BIN
#      when set, else the first of `lingospeak-eval` on PATH and the
#      eval checkout's `.venv/bin/lingospeak-eval` providing it.
# The remaining gate environment is preflighted by the gate itself, each
# item named: LINGOSPEAK_AVATAR_PACKAGE, LINGOSPEAK_AVATAR_ENCODER_RESOURCE,
# LINGOSPEAK_RUNTIME_ROOT, LINGOSPEAK_FACE_LANDMARKER_MODEL when set,
# ffmpeg, and the eval scoring arms (SyncNet, NISQA).
#
# Overrides: LINGOSPEAK_EVAL_ROOT, LINGOSPEAK_EVAL_BIN,
# G1_CANDIDATE_REF (default HEAD), G1_BASELINE_REF (default origin/main;
# fetch it first), G1_WORK_DIR (default <repo>/gate-work).
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
REPO_ROOT="$PWD"

fail() {
  echo "g1-gate: preflight: $1" >&2
  exit 2
}

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  sed -n '2,44p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 0
fi

# --- no shared or per-side target directories ------------------------------
work_dir_args=0
for arg in "$@"; do
  case "$arg" in
    --baseline-target-dir*|--candidate-target-dir*|--target-dir*|--cargo-target-dir*|--shared-target-dir*|--shared-dir*)
      fail "$arg is not accepted: the gate derives a separate target and build directory per ref from --work-dir; a shared directory would compare a build with itself"
      ;;
    --work-dir|--work-dir=*)
      work_dir_args=$((work_dir_args + 1))
      ;;
  esac
done
[ "$work_dir_args" -le 1 ] || fail "--work-dir may be given at most once (the gate derives the per-ref directories from this one root)"

# --- eval checkout --------------------------------------------------------
EVAL_ROOT="${LINGOSPEAK_EVAL_ROOT:-}"
if [ -z "$EVAL_ROOT" ]; then
  COMMON_DIR="$(git rev-parse --git-common-dir)"
  case "$COMMON_DIR" in
    /*) ;;
    *) COMMON_DIR="$REPO_ROOT/$COMMON_DIR" ;;
  esac
  MAIN_ROOT="$(dirname "$COMMON_DIR")"
  for candidate in "$(dirname "$REPO_ROOT")/lingospeak-eval" "$(dirname "$MAIN_ROOT")/lingospeak-eval"; do
    if [ -f "$candidate/scenarios/avatar-quality/manifest-v2.json" ]; then
      EVAL_ROOT="$candidate"
      break
    fi
  done
fi
[ -n "$EVAL_ROOT" ] || fail "eval checkout not found: set LINGOSPEAK_EVAL_ROOT to a lingospeak-eval checkout (or place one beside this repo's main checkout)"
MANIFEST="$EVAL_ROOT/scenarios/avatar-quality/manifest-v2.json"
[ -f "$MANIFEST" ] || fail "generation 2 corpus manifest missing: $MANIFEST (there is no fallback to the generation 1 manifest; is $EVAL_ROOT a current lingospeak-eval checkout?)"

# --- corpus completeness --------------------------------------------------
CORPUS_ROOT="${LINGOSPEAK_AVATAR_CORPUS:-}"
[ -n "$CORPUS_ROOT" ] || fail "LINGOSPEAK_AVATAR_CORPUS is not set (the corpus root holding the pinned WAV bytes; there is no default)"

command -v python3 >/dev/null 2>&1 || fail "python3 not found on PATH (needed to read the corpus manifest)"
missing="$(
python3 - "$MANIFEST" "$CORPUS_ROOT" <<'PY'
import json
import sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if manifest.get("version") != 2:
    print(f"corpus manifest is not generation 2: version={manifest.get('version')!r} (manifest-v2.json required)")
    sys.exit(1)
root = Path(sys.argv[2]).expanduser()
missing = [c for c in manifest.get("clips", []) if not (root / c["file"]).is_file()]
for clip in missing:
    print(f"corpus clip missing: {clip['id']} ({clip['file']}) under {root}")
sys.exit(1 if missing else 0)
PY
)" || {
  echo "$missing" >&2
  fail "corpus incomplete under LINGOSPEAK_AVATAR_CORPUS=$CORPUS_ROOT: every generation 2 manifest clip must be present before any render"
}

# Every clip byte-checked against its manifest pin by the eval corpus
# checker itself (it writes nothing). The checker needs numpy, so name
# a python without it here instead of letting the checker traceback
# and misattribute the failure to the corpus.
if [ -x "$EVAL_ROOT/.venv/bin/python" ]; then
  CORPUS_CHECK_PY="$EVAL_ROOT/.venv/bin/python"
else
  CORPUS_CHECK_PY="python3"
fi
"$CORPUS_CHECK_PY" -c 'import numpy' >/dev/null 2>&1 \
  || fail "eval python with numpy not found: the corpus checker at $EVAL_ROOT/scenarios/avatar-quality/build.py needs the eval checkout's .venv python (or a python3 with numpy installed)"
"$CORPUS_CHECK_PY" "$EVAL_ROOT/scenarios/avatar-quality/build.py" --check --manifest "$MANIFEST" \
  || fail "corpus check failed (see above): every clip must match its generation 2 manifest pin"

# --- eval binary ------------------------------------------------------------
EVAL_BIN=""
if [ -n "${LINGOSPEAK_EVAL_BIN:-}" ]; then
  [ -x "$LINGOSPEAK_EVAL_BIN" ] || fail "LINGOSPEAK_EVAL_BIN=$LINGOSPEAK_EVAL_BIN is not executable"
  "$LINGOSPEAK_EVAL_BIN" gate offline --help >/dev/null 2>&1 \
    || fail "LINGOSPEAK_EVAL_BIN=$LINGOSPEAK_EVAL_BIN does not provide 'gate offline': update the lingospeak-eval checkout (or unset LINGOSPEAK_EVAL_BIN)"
  EVAL_BIN="$LINGOSPEAK_EVAL_BIN"
else
  for candidate in "$(command -v lingospeak-eval 2>/dev/null || true)" "$EVAL_ROOT/.venv/bin/lingospeak-eval"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ] && "$candidate" gate offline --help >/dev/null 2>&1; then
      EVAL_BIN="$candidate"
      break
    fi
  done
fi
[ -n "$EVAL_BIN" ] || fail "no lingospeak-eval binary providing 'gate offline' found: update the eval checkout at $EVAL_ROOT (or set LINGOSPEAK_EVAL_BIN)"

# --- gate -------------------------------------------------------------------
echo "==> G1 offline quality gate (candidate ${G1_CANDIDATE_REF:-HEAD} vs baseline ${G1_BASELINE_REF:-origin/main})"
exec "$EVAL_BIN" gate offline \
  --repo plugins \
  --repo-root "$REPO_ROOT" \
  --candidate-ref "${G1_CANDIDATE_REF:-HEAD}" \
  --baseline-ref "${G1_BASELINE_REF:-origin/main}" \
  --work-dir "${G1_WORK_DIR:-$REPO_ROOT/gate-work}" \
  "$@"
