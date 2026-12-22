#!/usr/bin/env bash
# Local check for this repository: the version surfaces agree, the Python
# type check and test suite pass (per CONTRIBUTING.md at the repository
# root). The Node checks are listed in CONTRIBUTING.md and run in the
# nodejs/livekit-plugins-lingospeak directory.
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
  echo "check: blocked: .venv/bin/python missing; create the environment per CONTRIBUTING.md at the repository root" >&2
  exit 3
fi
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/

echo "check.sh: all checks passed"
