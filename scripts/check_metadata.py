"""Check package metadata and the links in the shipped documentation (offline).

    python3 scripts/check_metadata.py

Versions are checked by ``scripts/sync_version.py --check``.
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlparse

REPOSITORY_URL = "https://github.com/LingoSpeak/livekit-plugins-lingospeak"

root = Path(__file__).resolve().parents[1]
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)


def is_https_url(text):
    if not isinstance(text, str):
        return False
    parts = urlparse(text.strip())
    return parts.scheme == "https" and bool(parts.netloc)


packages = {
    "python/livekit-plugins-lingospeak": "pyproject.toml",
    "python/pipecat-lingospeak": "pyproject.toml",
}
for rel_dir, manifest_name in packages.items():
    pkg_dir = root / rel_dir
    data = tomllib.loads((pkg_dir / manifest_name).read_text(encoding="utf-8"))
    project = data.get("project", {})
    check(
        project.get("urls", {}).get("Repository") == REPOSITORY_URL,
        f"{rel_dir}: project.urls.Repository is not {REPOSITORY_URL}",
    )
    for label, url in sorted(project.get("urls", {}).items()):
        check(
            is_https_url(url),
            f"{rel_dir}: project.urls.{label} is not a well-formed https URL: {url!r}",
        )
    check(bool(project.get("name")), f"{rel_dir}: project.name is missing")
    check(bool(project.get("requires-python")), f"{rel_dir}: project.requires-python is missing")
    check(bool(project.get("license")), f"{rel_dir}: license metadata is missing")
    readme = project.get("readme")
    if isinstance(readme, str):
        check((pkg_dir / readme).is_file(), f"{rel_dir}: readme {readme} does not exist")
    check((pkg_dir / "LICENSE").is_file(), f"{rel_dir}: LICENSE does not exist")

node_dir = root / "nodejs/livekit-plugins-lingospeak"
manifest = json.loads((node_dir / "package.json").read_text(encoding="utf-8"))
repo_url = (manifest.get("repository") or {}).get("url", "")
check(
    repo_url == f"git+{REPOSITORY_URL}.git",
    f"nodejs: repository.url is not git+{REPOSITORY_URL}.git: {repo_url!r}",
)
homepage = manifest.get("homepage")
check(
    homepage is None or is_https_url(homepage),
    f"nodejs: homepage is not a well-formed https URL: {homepage!r}",
)
for script in ("typecheck", "test", "build", "lint", "format:check", "coverage"):
    check(script in manifest.get("scripts", {}), f"nodejs: scripts.{script} is missing")
check(bool(manifest.get("engines", {}).get("node")), "nodejs: engines.node is missing")
check((node_dir / "LICENSE").is_file(), "nodejs: LICENSE does not exist")

link_re = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
readmes = [
    root / "README.md",
    root / "CONTRIBUTING.md",
    root / "SECURITY.md",
    root / "python/livekit-plugins-lingospeak/README.md",
    root / "python/pipecat-lingospeak/README.md",
    node_dir / "README.md",
]
for readme in readmes:
    check(readme.is_file(), f"{readme.relative_to(root)}: file does not exist")
    if not readme.is_file():
        continue
    for target in link_re.findall(readme.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        path_part = target.split("#", 1)[0]
        if not path_part:
            continue
        check(
            (readme.parent / path_part).exists(),
            f"{readme.relative_to(root)}: linked file {target} does not exist",
        )
    for url in re.findall(r"https://[^\s)\"'<>]+", readme.read_text(encoding="utf-8")):
        check(is_https_url(url.rstrip(".,")), f"{readme.relative_to(root)}: malformed URL {url!r}")

for failure in failures:
    print(f"metadata: {failure}", file=sys.stderr)
if failures:
    raise SystemExit(1)
print("metadata: package metadata and links are well formed")
