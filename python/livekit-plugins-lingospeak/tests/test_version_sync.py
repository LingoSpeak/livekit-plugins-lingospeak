"""Single version source test.

``version.py`` is the only hand-edited version literal (hatch reads it for
the Python build). The Node surfaces in ``package.json`` and
``package-lock.json`` are derived from it by ``scripts/sync_version.py``.
This test fails when any surface differs from ``version.py``.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
VERSION_PY = (
    REPO_ROOT
    / "python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py"
)
NODE_DIR = REPO_ROOT / "nodejs/livekit-plugins-lingospeak"
SEMVER_RE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")


def source_version() -> str:
    tree = ast.parse(VERSION_PY.read_text(encoding="utf-8"), filename=str(VERSION_PY))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets
        ):
            assert isinstance(node.value, ast.Constant)
            assert isinstance(node.value.value, str)
            return node.value.value
    raise AssertionError(f"no __version__ assignment in {VERSION_PY}")


def test_version_is_bare_semver() -> None:
    assert SEMVER_RE.fullmatch(source_version()), source_version()


def test_python_and_node_versions_agree() -> None:
    version = source_version()
    manifest = json.loads((NODE_DIR / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((NODE_DIR / "package-lock.json").read_text(encoding="utf-8"))
    assert manifest["version"] == version
    assert lock["version"] == version
    assert lock["packages"][""]["version"] == version


def test_sync_script_check_passes() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/sync_version.py", "--check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert source_version() in result.stdout
