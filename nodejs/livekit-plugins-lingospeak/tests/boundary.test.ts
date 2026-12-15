/**
 * Avatar-only boundary test (issue 69, P0.2), Node side.
 *
 * The Node sender package is avatar-only: speech audio in, lip-synced
 * audio and video out through the customer's own pipeline. This test
 * fails if product code under `src/` imports a provider package
 * (STT/TTS/LLM/VAD) or if `package.json` declares a provider dependency.
 * Imports are read statically from `import`, `export ... from`,
 * `require()` and dynamic `import()` specifiers.
 *
 * Exempt by path (explicit list, never scanned as product code):
 * - `tests/` in this package (test code, not shipped)
 * - `dist/` (generated build output)
 * - `python/livekit-plugins-lingospeak/tests/` (Python test code)
 */
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const SRC_ROOT = join(REPO_ROOT, "nodejs/livekit-plugins-lingospeak/src");
const MANIFEST = join(REPO_ROOT, "nodejs/livekit-plugins-lingospeak/package.json");

const EXEMPT_PATHS = [
  "python/livekit-plugins-lingospeak/tests",
  "nodejs/livekit-plugins-lingospeak/tests",
  "nodejs/livekit-plugins-lingospeak/dist",
];

const FORBIDDEN_PACKAGES: Record<string, true> = {
  "assemblyai": true,
  "aws-sdk": true,
  "cartesia": true,
  "deepgram": true,
  "elevenlabs": true,
  "kokoro-js": true,
  "onnxruntime-node": true,
  "onnxruntime-web": true,
  "openai": true,
  "sherpa-onnx": true,
};

const FORBIDDEN_PREFIXES = [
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
];

const FILE_SUFFIXES = [".ts", ".js", ".mts", ".cts", ".mjs", ".cjs"];

const IMPORT_PATTERN =
  /(?:import|export)\s+(?:[^'"()]*?\s+from\s+)?['"]([^'"]+)['"]|(?:require|import)\s*\(\s*['"]([^'"]+)['"]\s*\)/g;

function packageName(specifier: string): string {
  const parts = specifier.split("/");
  if (specifier.startsWith("@") && parts.length >= 2) {
    return `${parts[0]}/${parts[1]}`;
  }
  return parts[0];
}

function forbiddenReason(specifier: string): string | null {
  if (specifier.startsWith(".") || specifier.startsWith("/") || specifier.startsWith("node:")) {
    return null;
  }
  const package_ = packageName(specifier);
  if (package_.startsWith("@livekit/agents-plugin-")) {
    return "LiveKit Node provider plugin";
  }
  if (FORBIDDEN_PACKAGES[package_] === true || package_.startsWith("kokoro")) {
    return "STT/TTS/LLM/VAD provider package";
  }
  if (FORBIDDEN_PREFIXES.some((prefix) => specifier.startsWith(prefix))) {
    return "STT/TTS/LLM/VAD provider package";
  }
  return null;
}

function forbiddenDependencyReason(name: string): string | null {
  const lowered = name.toLowerCase();
  if (lowered.startsWith("@livekit/agents-plugin-")) {
    return "LiveKit Node provider plugin";
  }
  if (FORBIDDEN_PACKAGES[lowered] === true || lowered.startsWith("kokoro")) {
    return "STT/TTS/LLM/VAD provider package";
  }
  if (FORBIDDEN_PREFIXES.some((prefix) => lowered.startsWith(prefix))) {
    return "STT/TTS/LLM/VAD provider package";
  }
  return null;
}

function productFiles(dir: string): string[] {
  const found: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      found.push(...productFiles(full));
    } else if (entry.isFile() && FILE_SUFFIXES.some((suffix) => entry.name.endsWith(suffix))) {
      found.push(full);
    }
  }
  return found.sort();
}

function specifiersIn(path: string): { line: number; specifier: string }[] {
  const text = readFileSync(path, "utf8");
  const found: { line: number; specifier: string }[] = [];
  for (const match of text.matchAll(IMPORT_PATTERN)) {
    const specifier = match[1] ?? match[2] ?? "";
    const line = text.slice(0, match.index).split("\n").length;
    found.push({ line, specifier });
  }
  return found;
}

describe("avatar-only boundary (Node)", () => {
  it("product src has no provider imports", () => {
    expect(existsSync(SRC_ROOT)).toBe(true);
    const files = productFiles(SRC_ROOT);
    expect(files.length).toBeGreaterThan(0);
    const violations: string[] = [];
    let importCount = 0;
    for (const file of files) {
      for (const { line, specifier } of specifiersIn(file)) {
        importCount += 1;
        const reason = forbiddenReason(specifier);
        if (reason) {
          violations.push(`${relative(REPO_ROOT, file)}:${line}: import ${specifier} (${reason})`);
        }
      }
    }
    expect(importCount).toBeGreaterThan(0);
    expect(violations).toEqual([]);
  });

  it("package.json declares no provider dependencies", () => {
    const manifest = JSON.parse(readFileSync(MANIFEST, "utf8")) as Record<string, unknown>;
    const names: string[] = [];
    for (const field of ["dependencies", "devDependencies", "peerDependencies", "optionalDependencies"]) {
      const group = manifest[field];
      if (group && typeof group === "object") {
        names.push(...Object.keys(group as Record<string, string>));
      }
    }
    expect(names.length).toBeGreaterThan(0);
    const violations = names
      .map((name) => ({ name, reason: forbiddenDependencyReason(name) }))
      .filter((entry) => entry.reason !== null)
      .map((entry) => `package.json: ${entry.name} (${entry.reason})`);
    expect(violations).toEqual([]);
  });

  it("exempt paths are explicit and outside product src", () => {
    expect(EXEMPT_PATHS).toEqual([
      "python/livekit-plugins-lingospeak/tests",
      "nodejs/livekit-plugins-lingospeak/tests",
      "nodejs/livekit-plugins-lingospeak/dist",
    ]);
    const srcRel = relative(REPO_ROOT, SRC_ROOT).split(sep).join("/");
    for (const exempt of EXEMPT_PATHS) {
      expect(srcRel === exempt || srcRel.startsWith(`${exempt}/`)).toBe(false);
    }
    expect(existsSync(join(REPO_ROOT, "nodejs/livekit-plugins-lingospeak/tests"))).toBe(true);
    expect(existsSync(join(REPO_ROOT, "python/livekit-plugins-lingospeak/tests"))).toBe(true);
  });
});
