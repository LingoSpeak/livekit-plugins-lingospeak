"""Single version source test.

``version.py`` is the only hand-edited version literal (hatch reads it for
the Python build). The Pipecat ``version.py`` and the Node surfaces in
``package.json`` and ``package-lock.json`` are derived from it by ``scripts/sync_version.py``.
This test fails when any surface differs from ``version.py``.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
VERSION_PY = REPO_ROOT / "python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py"
PIPECAT_VERSION_PY = REPO_ROOT / "python/pipecat-lingospeak/lingospeak_pipecat/version.py"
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


def test_all_package_versions_agree() -> None:
    version = source_version()
    assert f'__version__ = "{version}"' in PIPECAT_VERSION_PY.read_text(encoding="utf-8")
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


def _diverged_copies(module, tmp_path: Path, monkeypatch) -> dict[str, Path]:
    """Point the script at copies of all three derived files, each set to 0.0.1."""
    version = source_version()
    copies = {}
    for attribute, source in (
        ("PIPECAT_VERSION_PY", PIPECAT_VERSION_PY),
        ("PACKAGE_JSON", NODE_DIR / "package.json"),
        ("PACKAGE_LOCK", NODE_DIR / "package-lock.json"),
    ):
        text = source.read_text(encoding="utf-8")
        old = f'"{version}"'
        assert old in text, source
        copy = tmp_path / source.name
        copy.write_text(text.replace(old, '"0.0.1"'), encoding="utf-8")
        monkeypatch.setattr(module, attribute, copy)
        copies[attribute] = copy
    return copies


def test_sync_write_path_converges_diverged_surfaces(tmp_path, monkeypatch) -> None:
    module = _load_sync_module()
    copies = _diverged_copies(module, tmp_path, monkeypatch)

    assert len(module.mismatches("9.9.9")) == 4
    module.sync("9.9.9")

    assert module.mismatches("9.9.9") == []
    assert '__version__ = "9.9.9"' in copies["PIPECAT_VERSION_PY"].read_text(encoding="utf-8")
    assert json.loads(copies["PACKAGE_JSON"].read_text(encoding="utf-8"))["version"] == "9.9.9"
    lock = json.loads(copies["PACKAGE_LOCK"].read_text(encoding="utf-8"))
    assert lock["version"] == "9.9.9"
    assert lock["packages"][""]["version"] == "9.9.9"


def test_sync_failure_writes_nothing(tmp_path, monkeypatch) -> None:
    module = _load_sync_module()
    copies = _diverged_copies(module, tmp_path, monkeypatch)
    # Break the last pattern the sync rewrites: the root package version line
    # disappears, so computation fails after the other files were computed.
    lock_copy = copies["PACKAGE_LOCK"]
    lock_text = lock_copy.read_text(encoding="utf-8")
    broken = lock_text.replace('\n      "version": "0.0.1"', "", 1)
    assert broken != lock_text
    lock_copy.write_text(broken, encoding="utf-8")
    before = {path: path.read_bytes() for path in copies.values()}

    with pytest.raises(ValueError):
        module.sync("9.9.9")

    assert {path: path.read_bytes() for path in copies.values()} == before
