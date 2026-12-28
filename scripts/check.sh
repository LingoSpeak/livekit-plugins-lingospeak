#!/usr/bin/env bash
# Local check for this repository: the version surfaces agree, the package
# metadata and links are well formed, the Python type checks and test
# suites pass (per CONTRIBUTING.md at the repository root), and the built
# wheels import outside the source tree. The Node checks are listed in
# CONTRIBUTING.md and run in the nodejs/livekit-plugins-lingospeak
# directory. No step needs a private service or dataset.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
if [ -x /opt/homebrew/bin/uv ]; then
  PATH="/opt/homebrew/bin:$PATH"
fi

echo "==> version surfaces agree"
python3 scripts/sync_version.py --check

echo "==> package metadata and links"
# The interpreter from .venv: tomllib needs Python 3.11 or later.
if [ ! -x .venv/bin/python ]; then
  echo "check: blocked: .venv/bin/python missing; create the environment per CONTRIBUTING.md at the repository root" >&2
  exit 3
fi
.venv/bin/python scripts/check_metadata.py

echo "==> Python type check and tests"
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/pyright --pythonpath .venv/bin/python -p python/pipecat-lingospeak
.venv/bin/python -m pytest --import-mode=importlib python/livekit-plugins-lingospeak/tests python/pipecat-lingospeak/tests

echo "==> installed wheels import outside the source tree"
.venv/bin/python scripts/check_wheel_import.py

echo "check.sh: all checks passed"
