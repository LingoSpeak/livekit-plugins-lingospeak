"""Avatar-only boundary test (issue 69, P0.2).

The plugins package is avatar-only: speech audio in, lip-synced audio and
video out. Customers bring their own STT, LLM, TTS and VAD, or raw PCM.
This test fails if product code imports a provider package or declares a
provider dependency. Python imports are read with the AST, Node imports
with import/export/require/dynamic-import parsing, and every package
manifest in the repo is checked for declared dependencies, including
``[build-system] requires``.

Relative imports are resolved against the importing package and fail
when they escape the top-level package, leave the lingospeak package,
land on a provider module, or resolve to an exempt path. Node relative
imports must stay inside the Node product ``src/`` tree. Dynamic
imports fail closed on any non-literal argument.

Product code scanned here:

- ``python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/``
- ``nodejs/livekit-plugins-lingospeak/src/``
- every ``pyproject.toml`` and ``package.json`` in the repo except the
  exempt generated trees below

Exempt by path (explicit list, never scanned as product code, and never
importable from scanned code):

- ``python/livekit-plugins-lingospeak/tests/`` (test code, not shipped)
- ``nodejs/livekit-plugins-lingospeak/tests/`` (test code, not shipped)
- ``nodejs/livekit-plugins-lingospeak/dist/`` (generated build output)
"""

from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
IMPORT_ROOT = REPO_ROOT / "python/livekit-plugins-lingospeak"
PYTHON_PRODUCT_ROOT = IMPORT_ROOT / "livekit/plugins/lingospeak"
NODE_PRODUCT_ROOT = REPO_ROOT / "nodejs/livekit-plugins-lingospeak/src"

EXEMPT_PATHS = [
    "python/livekit-plugins-lingospeak/tests",
    "nodejs/livekit-plugins-lingospeak/tests",
    "nodejs/livekit-plugins-lingospeak/dist",
]

SKIP_DIR_NAMES = {".git", ".venv", "__pycache__", "dist", "node_modules"}

EXPECTED_PYPROJECTS = [
    "python/livekit-plugins-lingospeak/pyproject.toml",
    "python/pipecat-lingospeak/pyproject.toml",
]
EXPECTED_PACKAGE_JSONS = ["nodejs/livekit-plugins-lingospeak/package.json"]

FORBIDDEN_PYTHON_TOP_LEVELS = {
    "anthropic",
    "assemblyai",
    "boto3",
    "botocore",
    "cartesia",
    "cohere",
    "deepgram",
    "deepspeech",
    "elevenlabs",
    "faster_whisper",
    "google",
    "groq",
    "kokoro",
    "kokoro_onnx",
    "mistralai",
    "onnxruntime",
    "openai",
    "piper",
    "sherpa_onnx",
    "speech_recognition",
    "speechmatics",
    "vosk",
    "whisper",
    "whisperx",
}

FORBIDDEN_PYTHON_PREFIXES = (
    "azure.cognitiveservices",
    "google.cloud.speech",
    "google.cloud.texttospeech",
)

FORBIDDEN_PYPI_NAMES = {
    "anthropic",
    "assemblyai",
    "boto3",
    "botocore",
    "cartesia",
    "cohere",
    "deepgram-sdk",
    "deepspeech",
    "elevenlabs",
    "faster-whisper",
    "google-cloud-speech",
    "google-cloud-texttospeech",
    "google-generativeai",
    "groq",
    "kokoro",
    "kokoro-onnx",
    "mistralai",
    "onnxruntime",
    "onnxruntime-gpu",
    "onnxruntime-silicon",
    "openai",
    "openai-whisper",
    "piper-tts",
    "sherpa-onnx",
    "speechmatics",
    "speechrecognition",
    "vosk",
    "whisper",
    "whisperx",
}

FORBIDDEN_LIVEKIT_AGENTS_EXTRAS = {
    "anthropic",
    "aws",
    "azure",
    "cartesia",
    "cohere",
    "deepgram",
    "elevenlabs",
    "fal",
    "google",
    "groq",
    "mistralai",
    "openai",
    "perplexity",
    "realtime",
    "silero",
    "speechmatics",
}

FORBIDDEN_NODE_PACKAGES = {
    "assemblyai",
    "aws-sdk",
    "cartesia",
    "cohere-ai",
    "deepgram",
    "elevenlabs",
    "groq-sdk",
    "kokoro-js",
    "onnxruntime-node",
    "onnxruntime-web",
    "openai",
    "sherpa-onnx",
}

FORBIDDEN_NODE_PREFIXES = (
    "@anthropic-ai/",
    "@aws-sdk/client-bedrock",
    "@aws-sdk/client-bedrock-runtime",
    "@aws-sdk/client-polly",
    "@aws-sdk/client-transcribe",
    "@aws-sdk/client-transcribestreaming",
    "@cartesia/",
    "@deepgram/",
    "@elevenlabs/",
    "@google-cloud/",
    "@google/",
    "@livekit/agents-plugin-",
    "@mistralai/",
    "@speechmatics/",
)

NODE_IMPORT_PATTERN = re.compile(
    r"(?:import|export)\s+(?:[^'\"()]*?\s+from\s+)?['\"]([^'\"]+)['\"]"
    r"|(?:require|import)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)"
)

NODE_DYNAMIC_NONLITERAL_PATTERN = re.compile(r"import\s*\(\s*(?!['\"])")

NODE_FILE_SUFFIXES = {".ts", ".js", ".mts", ".cts", ".mjs", ".cjs"}


def forbidden_python_module(module: str) -> str | None:
    normalized = module.lower()
    if normalized == "livekit.plugins.lingospeak" or normalized.startswith(
        "livekit.plugins.lingospeak."
    ):
        return None
    if normalized.startswith("livekit.plugins."):
        return "LiveKit provider plugin other than lingospeak"
    if normalized.split(".", 1)[0] in FORBIDDEN_PYTHON_TOP_LEVELS:
        return "STT/TTS/LLM/VAD provider package"
    if normalized.startswith(FORBIDDEN_PYTHON_PREFIXES):
        return "STT/TTS provider package"
    return None


def split_dependency(declaration: str) -> tuple[str, set[str]]:
    match = re.match(r"^\s*([A-Za-z0-9._-]+)\s*(?:\[([^\]]*)\])?", declaration)
    if not match:
        return declaration.strip().lower(), set()
    extras = set()
    if match.group(2):
        extras = {part.strip().lower() for part in match.group(2).split(",") if part.strip()}
    return match.group(1).lower().replace("_", "-"), extras


def forbidden_python_dependency(declaration: str) -> str | None:
    name, extras = split_dependency(declaration)
    if name.startswith("livekit-plugins-") and name != "livekit-plugins-lingospeak":
        return "LiveKit provider plugin package"
    if name.startswith("onnxruntime"):
        return "ONNX inference runtime package (onnxruntime family)"
    if name in FORBIDDEN_PYPI_NAMES:
        return "STT/TTS/LLM/VAD provider package"
    if name == "livekit-agents" and extras & FORBIDDEN_LIVEKIT_AGENTS_EXTRAS:
        return "livekit-agents provider extra"
    return None


def node_package_name(specifier: str) -> str:
    parts = specifier.split("/")
    if specifier.startswith("@") and len(parts) >= 2:
        return "/".join(parts[:2])
    return parts[0]


def forbidden_node_specifier(specifier: str, importing_file: Path) -> str | None:
    if specifier.startswith(("node:", "/")):
        return None
    if specifier.startswith(("./", "../")) or specifier in {".", ".."}:
        resolved = (importing_file.parent / specifier).resolve()
        try:
            resolved.relative_to(NODE_PRODUCT_ROOT.resolve())
        except ValueError:
            return "relative import escapes product src tree"
        return None
    package = node_package_name(specifier)
    if package.startswith("@livekit/agents-plugin-"):
        return "LiveKit Node provider plugin"
    if package.startswith("onnxruntime"):
        return "ONNX inference runtime package (onnxruntime family)"
    if package in FORBIDDEN_NODE_PACKAGES or package.startswith("kokoro"):
        return "STT/TTS/LLM/VAD provider package"
    if specifier.startswith(FORBIDDEN_NODE_PREFIXES):
        return "STT/TTS/LLM/VAD provider package"
    return None


def forbidden_node_dependency(name: str) -> str | None:
    lowered = name.lower()
    if lowered.startswith("@livekit/agents-plugin-"):
        return "LiveKit Node provider plugin"
    if lowered.startswith("onnxruntime"):
        return "ONNX inference runtime package (onnxruntime family)"
    if lowered in FORBIDDEN_NODE_PACKAGES or lowered.startswith("kokoro"):
        return "STT/TTS/LLM/VAD provider package"
    if lowered.startswith(FORBIDDEN_NODE_PREFIXES):
        return "STT/TTS/LLM/VAD provider package"
    return None


def is_exempt(rel: str) -> bool:
    return any(rel == exempt or rel.startswith(exempt + "/") for exempt in EXEMPT_PATHS)


def dotted_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root)
    parts = list(rel.parts)
    parts[-1] = parts[-1].removesuffix(".py")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def package_parts(path: Path) -> list[str]:
    dotted = dotted_name(path, IMPORT_ROOT)
    parts = dotted.split(".") if dotted else []
    if path.name != "__init__.py" and parts:
        parts = parts[:-1]
    return parts


def resolve_relative(path: Path, level: int, module: str | None) -> str | None:
    pkg = package_parts(path)
    if level - 1 > len(pkg):
        return None
    anchor = pkg[: len(pkg) - (level - 1)] if level > 1 else pkg
    parts = anchor + (module.split(".") if module else [])
    return ".".join(parts)


def exempt_hit_for_dotted(dotted: str, importing_file: Path) -> str | None:
    if not dotted:
        return None
    search_roots = [REPO_ROOT, importing_file.parent, IMPORT_ROOT]
    seen: set[Path] = set()
    for root in search_roots:
        if root in seen:
            continue
        seen.add(root)
        base = root.joinpath(*dotted.split("."))
        for candidate in (Path(f"{base}.py"), base / "__init__.py", base):
            try:
                rel = candidate.resolve().relative_to(REPO_ROOT).as_posix()
            except (OSError, ValueError):
                continue
            if is_exempt(rel):
                return rel
    return None


def exempt_hit_for_relative(
    path: Path, level: int, module: str | None, aliases: list[str]
) -> str | None:
    start = path.parent
    escapes = False
    for _ in range(level - 1):
        start = start.parent
        try:
            start.resolve().relative_to(REPO_ROOT.resolve())
        except (OSError, ValueError):
            escapes = True
    if escapes:
        return "escapes repository root"
    module_parts = module.split(".") if module else []
    bases = [start.joinpath(*module_parts)] if module_parts else [start]
    for alias in aliases:
        bases.append(start.joinpath(*(module_parts + [alias])))
    for base in bases:
        for candidate in (Path(f"{base}.py"), base / "__init__.py", base):
            try:
                rel = candidate.resolve().relative_to(REPO_ROOT).as_posix()
            except (OSError, ValueError):
                continue
            if is_exempt(rel):
                return rel
    return None


def python_import_violations(path: Path) -> tuple[int, list[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel = path.relative_to(REPO_ROOT).as_posix()
    violations: list[str] = []
    count = 0

    def check_absolute(line: int, module: str) -> None:
        nonlocal count
        count += 1
        reason = forbidden_python_module(module)
        if reason:
            violations.append(f"{rel}:{line}: import {module} ({reason})")
            return
        hit = exempt_hit_for_dotted(module, path)
        if hit:
            violations.append(f"{rel}:{line}: import {module} (resolves to exempt module {hit})")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                check_absolute(node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module:
                    check_absolute(node.lineno, node.module)
            else:
                count += 1
                resolved = resolve_relative(path, node.level, node.module)
                if resolved is None:
                    violations.append(
                        f"{rel}:{node.lineno}: relative import escapes top-level package "
                        f"(level={node.level}, module={node.module or ''})"
                    )
                    continue
                aliases = [alias.name for alias in node.names]
                hit = exempt_hit_for_relative(path, node.level, node.module, aliases)
                within_product = resolved == "" or resolved.startswith("livekit.plugins.lingospeak")
                if hit:
                    violations.append(
                        f"{rel}:{node.lineno}: relative import {resolved or '.'} "
                        f"resolves to exempt module {hit}"
                    )
                elif not within_product:
                    violations.append(
                        f"{rel}:{node.lineno}: relative import {resolved} leaves the "
                        "lingospeak product package"
                    )
                else:
                    reason = forbidden_python_module(resolved) if resolved else None
                    if reason:
                        violations.append(f"{rel}:{node.lineno}: import {resolved} ({reason})")
                for alias in aliases:
                    if alias.lower() in FORBIDDEN_PYTHON_TOP_LEVELS:
                        violations.append(
                            f"{rel}:{node.lineno}: relative import of {alias} "
                            "(STT/TTS/LLM/VAD provider package)"
                        )
        elif isinstance(node, ast.Call):
            func = node.func
            name = ""
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in {"__import__", "import_module"}:
                first = node.args[0] if node.args else None
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    check_absolute(node.lineno, first.value)
                else:
                    count += 1
                    violations.append(
                        f"{rel}:{node.lineno}: dynamic import with non-literal argument "
                        "(fail closed; use a literal module name)"
                    )
    return count, violations


def node_import_violations(path: Path) -> tuple[int, list[str]]:
    text = path.read_text(encoding="utf-8")
    rel = path.relative_to(REPO_ROOT).as_posix()
    violations: list[str] = []
    count = 0
    for match in NODE_IMPORT_PATTERN.finditer(text):
        specifier = match.group(1) or match.group(2)
        count += 1
        line = text.count("\n", 0, match.start()) + 1
        reason = forbidden_node_specifier(specifier, path)
        if reason:
            violations.append(f"{rel}:{line}: import {specifier} ({reason})")
    for match in NODE_DYNAMIC_NONLITERAL_PATTERN.finditer(text):
        count += 1
        line = text.count("\n", 0, match.start()) + 1
        violations.append(f"{rel}:{line}: dynamic import with non-literal specifier (fail closed)")
    return count, violations


def python_product_files() -> list[Path]:
    return sorted(PYTHON_PRODUCT_ROOT.rglob("*.py"))


def node_product_files() -> list[Path]:
    return sorted(
        path
        for path in NODE_PRODUCT_ROOT.rglob("*")
        if path.is_file() and path.suffix in NODE_FILE_SUFFIXES
    )


def discovered_manifests() -> tuple[list[str], list[str]]:
    pyprojects: set[str] = set()
    package_jsons: set[str] = set()
    for path in sorted(REPO_ROOT.rglob("*")):
        if path.name not in {"pyproject.toml", "package.json"} or not path.is_file():
            continue
        rel_parts = path.relative_to(REPO_ROOT).parts
        if any(part in SKIP_DIR_NAMES for part in rel_parts[:-1]):
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if path.name == "pyproject.toml":
            pyprojects.add(rel)
        else:
            package_jsons.add(rel)
    return sorted(pyprojects), sorted(package_jsons)


def pyproject_declarations(rel: str) -> list[str]:
    manifest = tomllib.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
    project = manifest.get("project", {})
    declarations: list[str] = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        declarations.extend(group)
    declarations.extend(manifest.get("build-system", {}).get("requires", []))
    return declarations


def test_python_product_has_no_provider_imports() -> None:
    files = python_product_files()
    assert files, f"no Python product files found under {PYTHON_PRODUCT_ROOT}"
    violations: list[str] = []
    import_count = 0
    for path in files:
        count, found = python_import_violations(path)
        import_count += count
        violations.extend(found)
    assert import_count, "no Python imports found in product code"
    assert not violations, "provider imports in Python product code:\n" + "\n".join(violations)


def test_node_product_has_no_provider_imports() -> None:
    files = node_product_files()
    assert files, f"no Node product files found under {NODE_PRODUCT_ROOT}"
    violations: list[str] = []
    import_count = 0
    for path in files:
        count, found = node_import_violations(path)
        import_count += count
        violations.extend(found)
    assert import_count, "no Node imports found in product code"
    assert not violations, "provider imports in Node product code:\n" + "\n".join(violations)


def test_python_package_declares_no_provider_dependencies() -> None:
    pyprojects, _ = discovered_manifests()
    violations: list[str] = []
    declaration_count = 0
    for rel in pyprojects:
        for declaration in pyproject_declarations(rel):
            declaration_count += 1
            reason = forbidden_python_dependency(declaration)
            if reason:
                violations.append(f"{rel}: {declaration} ({reason})")
    assert declaration_count, "no Python dependencies parsed from pyproject manifests"
    assert not violations, "provider dependencies declared:\n" + "\n".join(violations)


def test_node_package_declares_no_provider_dependencies() -> None:
    _, package_jsons = discovered_manifests()
    violations: list[str] = []
    name_count = 0
    for rel in package_jsons:
        manifest = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
        names: list[str] = []
        for field in (
            "dependencies",
            "devDependencies",
            "peerDependencies",
            "optionalDependencies",
        ):
            names.extend(manifest.get(field, {}).keys())
        name_count += len(names)
        violations.extend(
            f"{rel}: {name} ({forbidden_node_dependency(name)})"
            for name in names
            if forbidden_node_dependency(name)
        )
    assert name_count, "no Node dependencies parsed from package manifests"
    assert not violations, "provider dependencies declared:\n" + "\n".join(violations)


def test_manifest_discovery_is_complete() -> None:
    pyprojects, package_jsons = discovered_manifests()
    assert pyprojects == EXPECTED_PYPROJECTS
    assert package_jsons == EXPECTED_PACKAGE_JSONS


def test_provider_lists_are_pinned() -> None:
    assert {
        "anthropic",
        "groq",
        "mistralai",
        "cohere",
        "speechmatics",
    } <= FORBIDDEN_PYTHON_TOP_LEVELS
    assert {"anthropic", "groq", "mistralai", "cohere", "speechmatics"} <= FORBIDDEN_PYPI_NAMES
    assert {"onnxruntime-silicon", "onnxruntime-gpu"} <= FORBIDDEN_PYPI_NAMES
    assert {"groq-sdk", "cohere-ai"} <= FORBIDDEN_NODE_PACKAGES
    assert "realtime" in FORBIDDEN_LIVEKIT_AGENTS_EXTRAS
    for name in FORBIDDEN_PYTHON_TOP_LEVELS:
        assert forbidden_python_module(name), name
        assert forbidden_python_module(f"{name}.client"), name
    for name in FORBIDDEN_PYPI_NAMES:
        assert forbidden_python_dependency(name), name
        assert forbidden_python_dependency(f"{name}>=1.0"), name
    for extra in FORBIDDEN_LIVEKIT_AGENTS_EXTRAS:
        assert forbidden_python_dependency(f"livekit-agents[{extra}]"), extra
    assert forbidden_python_dependency("onnxruntime-directml")
    for name in FORBIDDEN_NODE_PACKAGES:
        assert forbidden_node_dependency(name), name
    assert forbidden_node_dependency("@anthropic-ai/sdk")
    assert forbidden_node_dependency("@mistralai/mistralai")
    assert forbidden_node_dependency("onnxruntime-silicon")
    assert forbidden_node_dependency("onnxruntime-gpu")


def test_exempt_paths_are_explicit() -> None:
    assert EXEMPT_PATHS == [
        "python/livekit-plugins-lingospeak/tests",
        "nodejs/livekit-plugins-lingospeak/tests",
        "nodejs/livekit-plugins-lingospeak/dist",
    ]
    for rel in EXEMPT_PATHS[:2]:
        assert (REPO_ROOT / rel).is_dir(), f"exempt path no longer exists: {rel}"
    for path in python_product_files() + node_product_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        assert not any(rel == exempt or rel.startswith(exempt + "/") for exempt in EXEMPT_PATHS), (
            rel
        )


def test_python_module_classifier_flags_providers() -> None:
    flagged = [
        "anthropic",
        "anthropic.resources.messages",
        "cohere",
        "groq",
        "mistralai.client",
        "openai",
        "assemblyai",
        "deepgram",
        "elevenlabs",
        "cartesia",
        "google.genai",
        "google.cloud.aiplatform",
        "google.cloud.speech_v2",
        "onnxruntime",
        "livekit.plugins.openai",
        "livekit.plugins.google",
        "livekit.plugins.anthropic",
    ]
    for module in flagged:
        assert forbidden_python_module(module), module


def test_python_module_classifier_allows_product_and_framework() -> None:
    allowed = [
        "livekit.plugins.lingospeak",
        "livekit.plugins.lingospeak.avatar",
        "livekit.plugins.lingospeak._engine",
        "livekit.agents",
        "livekit.agents.voice.avatar",
        "livekit.rtc",
        "asyncio",
        "numpy",
        "websockets",
    ]
    for module in allowed:
        assert forbidden_python_module(module) is None, module


def test_python_dependency_classifier_cases() -> None:
    assert forbidden_python_dependency("anthropic>=0.40")
    assert forbidden_python_dependency("livekit-plugins-openai")
    assert forbidden_python_dependency("livekit-agents[google]")
    assert forbidden_python_dependency("livekit-agents[anthropic,openai]")
    assert forbidden_python_dependency("google-generativeai")
    assert forbidden_python_dependency("google-cloud-speech>=2")
    assert forbidden_python_dependency("onnxruntime-gpu")
    assert forbidden_python_dependency("livekit-agents[silero]")

    assert forbidden_python_dependency("livekit-plugins-lingospeak") is None
    assert forbidden_python_dependency("livekit-agents==1.9.2") is None
    assert forbidden_python_dependency("numpy>=2") is None


def test_node_specifier_classifier_cases() -> None:
    inside = NODE_PRODUCT_ROOT / "avatar-session.ts"
    flagged = [
        "@anthropic-ai/sdk",
        "@google/genai",
        "@google-cloud/aiplatform",
        "@google-cloud/speech",
        "@livekit/agents-plugin-openai",
        "@mistralai/mistralai",
        "groq-sdk",
        "cohere-ai",
        "openai",
        "onnxruntime-node",
        "kokoro-js",
    ]
    for specifier in flagged:
        assert forbidden_node_specifier(specifier, inside), specifier

    allowed = [
        "@livekit/agents",
        "@livekit/rtc-node",
        "livekit-client",
        "node:fs",
        "node:events",
    ]
    for specifier in allowed:
        assert forbidden_node_specifier(specifier, inside) is None, specifier

    assert forbidden_node_specifier("./constants.js", inside) is None
    assert forbidden_node_specifier("../../etc/passwd", inside)
    assert forbidden_node_specifier("../outside.ts", PYTHON_PRODUCT_ROOT / "x.py")
