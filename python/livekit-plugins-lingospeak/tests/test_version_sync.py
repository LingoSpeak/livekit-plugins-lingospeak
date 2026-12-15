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


def _load_sync_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sync_version_under_test", REPO_ROOT / "scripts" / "sync_version.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _diverged_copies(tmp_path: Path) -> tuple[Path, Path]:
    manifest = (NODE_DIR / "package.json").read_text(encoding="utf-8")
    lock = (NODE_DIR / "package-lock.json").read_text(encoding="utf-8")
    version = source_version()
    manifest_copy = tmp_path / "package.json"
    lock_copy = tmp_path / "package-lock.json"
    manifest_copy.write_text(manifest.replace(f'"version": "{version}"', '"version": "0.0.1"'), encoding="utf-8")
    lock_copy.write_text(lock.replace(f'"version": "{version}"', '"version": "0.0.1"'), encoding="utf-8")
    return manifest_copy, lock_copy


def test_sync_write_path_converges_diverged_surfaces(tmp_path, monkeypatch) -> None:
    module = _load_sync_module()
    manifest_copy, lock_copy = _diverged_copies(tmp_path)
    monkeypatch.setattr(module, "PACKAGE_JSON", manifest_copy)
    monkeypatch.setattr(module, "PACKAGE_LOCK", lock_copy)

    assert module.mismatches("9.9.9")
    module.sync("9.9.9")

    assert module.mismatches("9.9.9") == []
    assert json.loads(manifest_copy.read_text(encoding="utf-8"))["version"] == "9.9.9"
    lock = json.loads(lock_copy.read_text(encoding="utf-8"))
    assert lock["version"] == "9.9.9"
    assert lock["packages"][""]["version"] == "9.9.9"


def test_sync_failure_writes_nothing(tmp_path, monkeypatch) -> None:
    module = _load_sync_module()
    manifest_copy, lock_copy = _diverged_copies(tmp_path)
    # Break the lockfile pattern the sync rewrites: the root package
    # version line disappears, so replacement computation must fail
    # before either file is written.
    lock_text = lock_copy.read_text(encoding="utf-8")
    broken = lock_text.replace('\n      "version": "0.0.1"', "", 1)
    assert broken != lock_text
    lock_copy.write_text(broken, encoding="utf-8")
    manifest_before = manifest_copy.read_text(encoding="utf-8")

    monkeypatch.setattr(module, "PACKAGE_JSON", manifest_copy)
    monkeypatch.setattr(module, "PACKAGE_LOCK", lock_copy)

    try:
        module.sync("9.9.9")
    except ValueError:
        pass
    else:
        raise AssertionError("sync should have failed on the broken lockfile")
    assert manifest_copy.read_text(encoding="utf-8") == manifest_before
