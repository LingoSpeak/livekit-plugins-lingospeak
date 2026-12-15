"""Single version source for the Python and Node packages.

``python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py``
is the only hand-edited version literal. Hatch reads it for the Python
build (``pyproject.toml`` declares ``dynamic = ["version"]``). This script
derives the Node surfaces from it:

    python3 scripts/sync_version.py           # sync Node files from version.py
    python3 scripts/sync_version.py --check   # fail if any surface differs

Node surfaces synced: ``package.json`` ``version`` and the root package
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
VERSION_PY = (
    REPO_ROOT
    / "python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py"
)
NODE_DIR = REPO_ROOT / "nodejs/livekit-plugins-lingospeak"
PACKAGE_JSON = NODE_DIR / "package.json"
PACKAGE_LOCK = NODE_DIR / "package-lock.json"
PACKAGE_NAME = "@lingospeak/livekit-plugin-lingospeak"
SEMVER_RE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")


def source_version() -> str:
    """Return the bare ``MAJOR.MINOR.PATCH`` literal from version.py."""
    tree = ast.parse(VERSION_PY.read_text(encoding="utf-8"), filename=str(VERSION_PY))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                version = node.value.value
                break
    else:
        raise ValueError(f"no __version__ assignment in {VERSION_PY}")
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
        "nodejs/livekit-plugins-lingospeak/package-lock.json (packages[\"\"])": lock["packages"][
            ""
        ]["version"],
    }


def mismatches(version: str) -> list[str]:
    return [
        f"{label}: {found} != version.py {version}"
        for label, found in node_versions().items()
        if found != version
    ]


def _replace_once(text: str, pattern: str, version: str, label: str) -> str:
    replaced, count = re.subn(pattern, rf"\g<1>{version}\g<3>", text, count=1)
    if count != 1:
        raise ValueError(f"could not locate version field in {label}")
    return replaced


def sync(version: str) -> None:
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
        r'(\n    "": \{\n      "name": "' + re.escape(PACKAGE_NAME) + r'",\n      "version"\s*:\s*")([^"]+)(")',
        version,
        str(PACKAGE_LOCK),
    )
    PACKAGE_JSON.write_text(manifest_text, encoding="utf-8")
    PACKAGE_LOCK.write_text(lock_text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if any Node version differs from version.py, without writing",
    )
    args = parser.parse_args(argv)
    version = source_version()
    if args.check:
        found = mismatches(version)
        if found:
            for line in found:
                print(line, file=sys.stderr)
            print(
                f"run python3 scripts/sync_version.py to sync Node from version.py {version}",
                file=sys.stderr,
            )
            return 1
        print(f"version {version} agrees across version.py, package.json and package-lock.json")
        return 0
    sync(version)
    remaining = mismatches(version)
    if remaining:
        for line in remaining:
            print(line, file=sys.stderr)
        return 1
    print(f"synced Node package.json and package-lock.json to version.py {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
