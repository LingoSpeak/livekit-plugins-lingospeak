"""Single version source for the LiveKit, Pipecat and Node packages.

``python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py``
is the only hand-edited version literal. Hatch reads it for the Python
build (``pyproject.toml`` declares ``dynamic = ["version"]``). This script
derives every other version surface from it:

    python3 scripts/sync_version.py           # sync from version.py
    python3 scripts/sync_version.py --check   # fail if any surface differs

Surfaces synced: ``lingospeak_pipecat/version.py``, the Node ``package.json`` ``version`` and the root package
versions in ``package-lock.json`` (top-level and ``packages[""]``).
Replacements are surgical, so file formatting outside the version strings
is preserved byte for byte.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_PY = REPO_ROOT / "python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py"
PIPECAT_VERSION_PY = REPO_ROOT / "python/pipecat-lingospeak/lingospeak_pipecat/version.py"
NODE_DIR = REPO_ROOT / "nodejs/livekit-plugins-lingospeak"
PACKAGE_JSON = NODE_DIR / "package.json"
PACKAGE_LOCK = NODE_DIR / "package-lock.json"
PACKAGE_NAME = "@lingospeak/livekit-plugin-lingospeak"
SEMVER_RE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")


def _literal_version(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return node.value.value
    raise ValueError(f"no __version__ assignment in {path}")


def source_version() -> str:
    """Return the bare ``MAJOR.MINOR.PATCH`` literal from version.py."""
    version = _literal_version(VERSION_PY)
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"__version__ is not bare MAJOR.MINOR.PATCH: {version!r}")
    return version


def node_versions() -> dict[str, str]:
    manifest = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    lock = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))
    if manifest.get("name") != PACKAGE_NAME or lock.get("name") != PACKAGE_NAME:
        raise ValueError(f"unexpected package name, expected {PACKAGE_NAME}")
    return {
        "nodejs/livekit-plugins-lingospeak/package.json": manifest["version"],
        "nodejs/livekit-plugins-lingospeak/package-lock.json (top-level)": lock["version"],
        'nodejs/livekit-plugins-lingospeak/package-lock.json (packages[""])': lock["packages"][""][
            "version"
        ],
    }


def mismatches(version: str) -> list[str]:
    found_versions = {
        "python/pipecat-lingospeak/lingospeak_pipecat/version.py": _literal_version(
            PIPECAT_VERSION_PY
        ),
        **node_versions(),
    }
    return [
        f"{label}: {found} != version.py {version}"
        for label, found in found_versions.items()
        if found != version
    ]


def _replace_once(text: str, pattern: str, version: str, label: str) -> str:
    replaced, count = re.subn(pattern, rf"\g<1>{version}\g<3>", text, count=1)
    if count != 1:
        raise ValueError(f"could not locate version field in {label}")
    return replaced


def sync(version: str) -> None:
    """Write ``version`` to every derived surface, or nothing if any one fails."""
    pipecat_text = _replace_once(
        PIPECAT_VERSION_PY.read_text(encoding="utf-8"),
        r'(?m)(^__version__\s*=\s*")([^"]+)(")',
        version,
        str(PIPECAT_VERSION_PY),
    )
    manifest_text = _replace_once(
        PACKAGE_JSON.read_text(encoding="utf-8"),
        r'("version"\s*:\s*")([^"]+)(")',
        version,
        str(PACKAGE_JSON),
    )
    lock_text = PACKAGE_LOCK.read_text(encoding="utf-8")
    lock_text = _replace_once(
        lock_text, r'(?m)(^  "version"\s*:\s*")([^"]+)(")', version, str(PACKAGE_LOCK)
    )
    lock_text = _replace_once(
        lock_text,
        r'(\n    "": \{\n      "name": "'
        + re.escape(PACKAGE_NAME)
        + r'",\n      "version"\s*:\s*")([^"]+)(")',
        version,
        str(PACKAGE_LOCK),
    )
    PIPECAT_VERSION_PY.write_text(pipecat_text, encoding="utf-8")
    PACKAGE_JSON.write_text(manifest_text, encoding="utf-8")
    PACKAGE_LOCK.write_text(lock_text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if any version differs from version.py, without writing",
    )
    args = parser.parse_args(argv)
    version = source_version()
    if args.check:
        found = mismatches(version)
        if found:
            for line in found:
                print(line, file=sys.stderr)
            print(
                f"run python3 scripts/sync_version.py to sync from version.py {version}",
                file=sys.stderr,
            )
            return 1
        print(f"version {version} agrees across all three packages")
        return 0
    sync(version)
    remaining = mismatches(version)
    if remaining:
        for line in remaining:
            print(line, file=sys.stderr)
        return 1
    print(f"synced Pipecat and Node versions to version.py {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
