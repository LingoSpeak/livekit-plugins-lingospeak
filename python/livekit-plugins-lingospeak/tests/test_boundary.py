"""Avatar-only boundary test (issue 69, P0.2).

The plugins package is avatar-only: speech audio in, lip-synced audio and
video out. Customers bring their own STT, LLM, TTS and VAD, or raw PCM.
This test fails if product code imports a provider package or declares a
provider dependency. Python imports are read with the AST, Node imports
with import/export/require/dynamic-import parsing, and both package
manifests are checked for declared dependencies.

Product code scanned here:

- ``python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/``
- ``nodejs/livekit-plugins-lingospeak/src/``
- ``python/livekit-plugins-lingospeak/pyproject.toml``
- ``nodejs/livekit-plugins-lingospeak/package.json``

Exempt by path (explicit list, never scanned as product code):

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
PYTHON_PRODUCT_ROOT = (
    REPO_ROOT / "python/livekit-plugins-lingospeak/livekit/plugins/lingospeak"
)
NODE_PRODUCT_ROOT = REPO_ROOT / "nodejs/livekit-plugins-lingospeak/src"
PYTHON_MANIFEST = REPO_ROOT / "python/livekit-plugins-lingospeak/pyproject.toml"
NODE_MANIFEST = REPO_ROOT / "nodejs/livekit-plugins-lingospeak/package.json"

EXEMPT_PATHS = [
    "python/livekit-plugins-lingospeak/tests",
    "nodejs/livekit-plugins-lingospeak/tests",
    "nodejs/livekit-plugins-lingospeak/dist",
]

FORBIDDEN_PYTHON_TOP_LEVELS = {
    "assemblyai",
    "boto3",
    "botocore",
    "cartesia",
    "deepgram",
    "deepspeech",
    "elevenlabs",
    "faster_whisper",
    "kokoro",
    "kokoro_onnx",
    "onnxruntime",
    "openai",
    "piper",
    "sherpa_onnx",
    "speech_recognition",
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
    "assemblyai",
    "boto3",
    "botocore",
    "cartesia",
    "deepgram-sdk",
    "deepspeech",
    "elevenlabs",
    "faster-whisper",
    "kokoro",
    "kokoro-onnx",
    "onnxruntime",
    "openai",
    "openai-whisper",
    "piper-tts",
    "sherpa-onnx",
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
    "deepgram",
    "elevenlabs",
    "fal",
    "google",
    "groq",
    "openai",
    "perplexity",
    "silero",
}

FORBIDDEN_NODE_PACKAGES = {
    "assemblyai",
    "aws-sdk",
    "cartesia",
    "deepgram",
    "elevenlabs",
    "kokoro-js",
    "onnxruntime-node",
    "onnxruntime-web",
    "openai",
    "sherpa-onnx",
}

FORBIDDEN_NODE_PREFIXES = (
    "@aws-sdk/client-bedrock",
    "@aws-sdk/client-bedrock-runtime",
    "@aws-sdk/client-polly",
    "@aws-sdk/client-transcribe",
    "@aws-sdk/client-transcribestreaming",
    "@cartesia/",
    "@deepgram/",
    "@elevenlabs/",
    "@google-cloud/speech",
    "@google-cloud/text-to-speech",
    "@livekit/agents-plugin-",
)

NODE_IMPORT_PATTERN = re.compile(
    r"(?:import|export)\s+(?:[^'\"()]*?\s+from\s+)?['\"]([^'\"]+)['\"]"
    r"|(?:require|import)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)"
)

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


def python_imports(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.lineno, node.module))
        elif isinstance(node, ast.Call):
            func = node.func
            name = ""
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in {"__import__", "import_module"} and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    found.append((node.lineno, first.value))
    return found


def node_package_name(specifier: str) -> str:
    parts = specifier.split("/")
    if specifier.startswith("@") and len(parts) >= 2:
        return "/".join(parts[:2])
    return parts[0]


def forbidden_node_specifier(specifier: str) -> str | None:
    if specifier.startswith((".", "/", "node:")):
        return None
    package = node_package_name(specifier)
    if package.startswith("@livekit/agents-plugin-"):
        return "LiveKit Node provider plugin"
    if package in FORBIDDEN_NODE_PACKAGES or package.startswith("kokoro"):
        return "STT/TTS/LLM/VAD provider package"
    if specifier.startswith(FORBIDDEN_NODE_PREFIXES):
        return "STT/TTS/LLM/VAD provider package"
    return None


def node_imports(path: Path) -> list[tuple[int, str]]:
    text = path.read_text(encoding="utf-8")
    found: list[tuple[int, str]] = []
    for match in NODE_IMPORT_PATTERN.finditer(text):
        specifier = match.group(1) or match.group(2)
        line = text.count("\n", 0, match.start()) + 1
        found.append((line, specifier))
    return found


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
    if name in FORBIDDEN_PYPI_NAMES:
        return "STT/TTS/LLM/VAD provider package"
    if name == "livekit-agents" and extras & FORBIDDEN_LIVEKIT_AGENTS_EXTRAS:
        return "livekit-agents provider extra"
    return None


def forbidden_node_dependency(name: str) -> str | None:
    lowered = name.lower()
    if lowered.startswith("@livekit/agents-plugin-"):
        return "LiveKit Node provider plugin"
    if lowered in FORBIDDEN_NODE_PACKAGES or lowered.startswith("kokoro"):
        return "STT/TTS/LLM/VAD provider package"
    if lowered.startswith(FORBIDDEN_NODE_PREFIXES):
        return "STT/TTS/LLM/VAD provider package"
    return None


def python_product_files() -> list[Path]:
    return sorted(PYTHON_PRODUCT_ROOT.rglob("*.py"))


def node_product_files() -> list[Path]:
    return sorted(
        path
        for path in NODE_PRODUCT_ROOT.rglob("*")
        if path.is_file() and path.suffix in NODE_FILE_SUFFIXES
    )


def test_python_product_has_no_provider_imports() -> None:
    files = python_product_files()
    assert files, f"no Python product files found under {PYTHON_PRODUCT_ROOT}"
    violations: list[str] = []
    import_count = 0
    for path in files:
        for line, module in python_imports(path):
            import_count += 1
            reason = forbidden_python_module(module)
            if reason:
                rel = path.relative_to(REPO_ROOT)
                violations.append(f"{rel}:{line}: import {module} ({reason})")
    assert import_count, "no Python imports found in product code"
    assert not violations, "provider imports in Python product code:\n" + "\n".join(violations)


def test_node_product_has_no_provider_imports() -> None:
    files = node_product_files()
    assert files, f"no Node product files found under {NODE_PRODUCT_ROOT}"
    violations: list[str] = []
    import_count = 0
    for path in files:
        for line, specifier in node_imports(path):
            import_count += 1
            reason = forbidden_node_specifier(specifier)
            if reason:
                rel = path.relative_to(REPO_ROOT)
                violations.append(f"{rel}:{line}: import {specifier} ({reason})")
    assert import_count, "no Node imports found in product code"
    assert not violations, "provider imports in Node product code:\n" + "\n".join(violations)


def test_python_package_declares_no_provider_dependencies() -> None:
    manifest = tomllib.loads(PYTHON_MANIFEST.read_text(encoding="utf-8"))
    project = manifest.get("project", {})
    declarations: list[str] = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        declarations.extend(group)
    assert declarations, "no Python dependencies parsed from pyproject.toml"
    violations = [
        f"pyproject.toml: {declaration} ({forbidden_python_dependency(declaration)})"
        for declaration in declarations
        if forbidden_python_dependency(declaration)
    ]
    assert not violations, "provider dependencies declared:\n" + "\n".join(violations)


def test_node_package_declares_no_provider_dependencies() -> None:
    manifest = json.loads(NODE_MANIFEST.read_text(encoding="utf-8"))
    names: list[str] = []
    for field in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        names.extend(manifest.get(field, {}).keys())
    assert names, "no Node dependencies parsed from package.json"
    violations = [
        f"package.json: {name} ({forbidden_node_dependency(name)})"
        for name in names
        if forbidden_node_dependency(name)
    ]
    assert not violations, "provider dependencies declared:\n" + "\n".join(violations)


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
        assert not any(rel == exempt or rel.startswith(exempt + "/") for exempt in EXEMPT_PATHS), rel
