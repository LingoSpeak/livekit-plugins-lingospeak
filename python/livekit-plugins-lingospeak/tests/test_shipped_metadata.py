"""Shipped-package metadata and dependency-pinning tests.

The Python README ships verbatim as the PyPI long description, so it must
stay customer-facing: no internal test infrastructure, no stale release
guidance and no implementation detail. Contributor-only instructions live
in DEVELOPMENT.md beside it, which the sdist allowlist excludes.

The build backend is exact-pinned in pyproject.toml. Direct dependencies
declare supported ranges there (a tested floor, below the next major), so
an end-user install resolves beside the customer's own current stack
instead of forcing it back to one exact version; every transitive
version is pinned in constraints.txt so test, audit and release
environments resolve to the same tree.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from livekit.plugins.lingospeak._engine import OLDEST_LINUX

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGE_ROOT = REPO_ROOT / "python/livekit-plugins-lingospeak"
SHIPPED_README = PACKAGE_ROOT / "README.md"
DEVELOPMENT_MD = PACKAGE_ROOT / "DEVELOPMENT.md"
PYPROJECT = PACKAGE_ROOT / "pyproject.toml"
CONSTRAINTS = PACKAGE_ROOT / "constraints.txt"
REQUIREMENTS_DEV = PACKAGE_ROOT / "requirements-dev.txt"
CONSTRAINTS_DEV = PACKAGE_ROOT / "constraints-dev.txt"

EXACT_PIN_RE = re.compile(r"^([A-Za-z0-9._-]+)==((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))$")
CONSTRAINT_LINE_RE = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;]+)(?:\s*;\s*.+)?$")

# Internal test-infra detail, stale version claims, and implementation
# detail that must never reach the PyPI long description.
# LSW_LIVEKIT stays here: it is the name of an already-public debug
# variable, so banning it in the shipped README does not disclose
# anything new.
FORBIDDEN_README_TEXT = [
    "LSW_LIVEKIT",
    "livekit-server",
    "21400",
    "sudo install",
    "cargo build",
    "--features onnx",
    "lingospeak-avatar-helper",
    "0.1.3",
    "0.1.15",
    "v0.1.0",
    "latest published PyPI build",
    "tests/test_examples.py",
]


def _pyproject() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def _constraints(path: Path = CONSTRAINTS) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = CONSTRAINT_LINE_RE.match(stripped)
        assert match, f"unpinned constraints line: {line!r}"
        name = match.group(1).lower().replace("_", "-")
        assert name not in pins, f"duplicate constraints pin: {name}"
        pins[name] = match.group(2)
    return pins


def test_shipped_readme_has_no_internal_or_stale_detail() -> None:
    text = SHIPPED_README.read_text(encoding="utf-8")
    lowered = text.lower()
    for forbidden in FORBIDDEN_README_TEXT:
        assert forbidden not in text, f"shipped README contains {forbidden!r}"
    assert "onnx" not in lowered
    assert "cargo" not in lowered
    # Words the owner description rule names outright, as whole words so
    # ordinary customer vocabulary containing them as substrings is fine.
    for word in ("rust", "engine"):
        assert not re.search(rf"\b{word}\b", lowered), f"shipped README uses {word!r}"


# Generic build-recipe vocabulary that must not appear in shipped sources.
# All terms apply to all shipped sources, including avatar.py.
BANNED_SHIPPED_SOURCE_TERMS = ("rust", "cargo", "crates")


def test_shipped_python_sources_name_no_internal_technology() -> None:
    # The wheel ships the livekit/ sources verbatim, so their public
    # descriptions must stay technology-neutral like the README: no
    # build-recipe or implementation terms in shipped code text. The
    # banned terms are generic build vocabulary, never a specific
    # internal name, so this guard itself publishes nothing.
    shipped = sorted((PACKAGE_ROOT / "livekit").rglob("*.py"))
    assert shipped, "no shipped python sources found"
    for path in shipped:
        text = path.read_text(encoding="utf-8")
        for term in BANNED_SHIPPED_SOURCE_TERMS:
            assert not re.search(rf"\b{term}\b", text, re.IGNORECASE), (
                f"{path.name} names an internal implementation"
            )


def test_readmes_state_the_oldest_linux_the_error_message_names() -> None:
    for relative in (
        "README.md",
        "python/livekit-plugins-lingospeak/README.md",
        "python/pipecat-lingospeak/README.md",
        "nodejs/livekit-plugins-lingospeak/README.md",
    ):
        text = " ".join((REPO_ROOT / relative).read_text(encoding="utf-8").split())
        assert OLDEST_LINUX in text, f"{relative} does not state {OLDEST_LINUX!r}"


def test_internal_instructions_survive_in_development_md() -> None:
    text = DEVELOPMENT_MD.read_text(encoding="utf-8")
    assert "LSW_LIVEKIT_AGENT_API_KEY" in text
    assert "livekit-server" in text


def test_development_md_is_not_shipped() -> None:
    targets = _pyproject()["tool"]["hatch"]["build"]["targets"]
    include = targets["sdist"]["include"]
    # The sdist allowlist is exactly the product tree, license and README;
    # anything else beside the README stays in the repository only.
    assert include == ["/livekit", "/LICENSE", "/README.md"]
    assert "DEVELOPMENT.md" not in include
    assert "constraints.txt" not in include
    # The wheel likewise ships only the product tree, never files that
    # merely sit beside the README in the repository.
    assert targets["wheel"]["packages"] == ["livekit"]


def test_build_backend_is_exact_pinned() -> None:
    requires = _pyproject()["build-system"]["requires"]
    assert len(requires) == 1
    assert EXACT_PIN_RE.match(requires[0]), requires[0]
    assert requires[0].lower().startswith("hatchling==")


RANGE_RE = re.compile(r"^([A-Za-z0-9._-]+)>=((?:\d+)\.(?:\d+)\.(?:\d+)),<2$")

# Tested floors for the shipped ranges: the oldest release of each direct
# dependency the plugin suite passes against. Raising a floor requires
# re-running the suite on the new floor; lowering one requires the same.
SUPPORTED_FLOORS = {
    "livekit-agents": (1, 9, 2),
    "livekit": (1, 2, 1),
}


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def test_direct_dependencies_declare_supported_ranges() -> None:
    declared: dict[str, tuple[int, ...]] = {}
    for declaration in _pyproject()["project"]["dependencies"]:
        match = RANGE_RE.match(declaration)
        assert match, f"direct dependency is not a floor-bounded range: {declaration}"
        declared[match.group(1).lower()] = _version_tuple(match.group(2))
    assert declared == SUPPORTED_FLOORS


def test_constraints_pin_the_full_transitive_tree() -> None:
    pins = _constraints()
    # The pinned direct versions must satisfy the shipped ranges (the
    # reproducible tree resolves inside the ranges end users get).
    for declaration in _pyproject()["project"]["dependencies"]:
        match = RANGE_RE.match(declaration)
        assert match, declaration
        name = match.group(1).lower().replace("_", "-")
        pinned = pins.get(name)
        assert pinned, f"{name} missing in constraints"
        pinned_tuple = _version_tuple(pinned)
        assert pinned_tuple >= _version_tuple(match.group(2)), (
            f"{name} pinned below its shipped floor in constraints"
        )
        assert pinned_tuple[0] < 2, f"{name} pinned outside its shipped range in constraints"
    # The tree is far larger than the two direct dependencies; a
    # constraints file with only direct pins would not pin transitives.
    # The exact count and the spot pins below are the staleness guard:
    # regenerating after a direct-pin change must update them together
    # with constraints.txt, so a silently dropped, added or re-resolved
    # transitive pin fails here instead of passing.
    assert len(pins) == 71, len(pins)
    spot_transitive_pins = {
        "aiohttp": "3.14.5",
        "attrs": "26.1.0",
        "av": "19.1.0",
        "grpcio": "1.86.1",
        "livekit-api": "2.1.0",
        "numpy": "2.5.5",
        "protobuf": "7.37.1",
        "pydantic": "2.14.4",
    }
    for name, version in spot_transitive_pins.items():
        assert pins.get(name) == version, f"transitive pin {name} missing or stale in constraints"


def test_dev_constraints_pin_the_test_tooling_tree() -> None:
    # The dev/test environment must not resolve whatever is newest:
    # requirements-dev.txt exact-pins each tool, and constraints-dev.txt
    # pins the tooling's full transitive tree at the same versions.
    # Both files are repository-only (the sdist allowlist above excludes
    # them) and never constrain end-user installs.
    tools: dict[str, str] = {}
    for line in REQUIREMENTS_DEV.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = EXACT_PIN_RE.match(stripped)
        assert match, f"unexact-pinned dev requirement: {line!r}"
        name = match.group(1).lower().replace("_", "-")
        assert name not in tools, f"duplicate dev requirement: {name}"
        tools[name] = match.group(2)
    assert set(tools) == {"pytest", "pyright", "build", "twine", "coverage", "ruff"}
    pins = _constraints(CONSTRAINTS_DEV)
    for name, version in tools.items():
        assert pins.get(name) == version, f"{name} missing or differs in dev constraints"
    # Spot transitives a floating resolution would silently move.
    for name in ("iniconfig", "packaging", "pluggy", "pyproject-hooks"):
        assert name in pins, f"tooling transitive {name} missing from dev constraints"
