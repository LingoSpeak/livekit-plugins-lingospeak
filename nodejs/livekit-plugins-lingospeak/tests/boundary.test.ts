/**
 * Avatar-only boundary test (issue 69, P0.2), Node side.
 *
 * The Node sender package is avatar-only: speech audio in, lip-synced
 * audio and video out through the customer's own pipeline. This test
 * fails if product code under `src/` imports a provider package
 * (STT/TTS/LLM/VAD) or if a discovered `package.json` declares a
 * provider dependency. Imports are read statically from `import`,
 * `export ... from`, `require()` and dynamic `import()` specifiers.
 * Relative imports must stay inside `src/`, dynamic imports with a
 * non-literal specifier fail closed, and manifests are discovered by
 * walking the repo (excluding generated and dependency trees) rather
 * than hard-coded.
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

const EXEMPT_PATHS = [
  "python/livekit-plugins-lingospeak/tests",
  "nodejs/livekit-plugins-lingospeak/tests",
  "nodejs/livekit-plugins-lingospeak/dist",
];

const EXPECTED_PACKAGE_JSONS = ["nodejs/livekit-plugins-lingospeak/package.json"];

const SKIP_DIR_NAMES: Record<string, true> = {
  ".git": true,
  ".venv": true,
  __pycache__: true,
  dist: true,
  node_modules: true,
};

const FORBIDDEN_PACKAGES: Record<string, true> = {
  assemblyai: true,
  "aws-sdk": true,
  cartesia: true,
  "cohere-ai": true,
  deepgram: true,
  elevenlabs: true,
  "groq-sdk": true,
  "kokoro-js": true,
  "onnxruntime-node": true,
  "onnxruntime-web": true,
  openai: true,
  "sherpa-onnx": true,
};

const FORBIDDEN_PREFIXES = [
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
];

const FILE_SUFFIXES = [".ts", ".js", ".mts", ".cts", ".mjs", ".cjs"];

const IMPORT_PATTERN =
  /(?:import|export)\s+(?:[^'"()]*?\s+from\s+)?['"]([^'"]+)['"]|(?:require|import)\s*\(\s*['"]([^'"]+)['"]\s*\)/g;

const DYNAMIC_NONLITERAL_PATTERN = /import\s*\(\s*(?!['"])/g;

function packageName(specifier: string): string {
  const parts = specifier.split("/");
  if (specifier.startsWith("@") && parts.length >= 2) {
    return `${parts[0]}/${parts[1]}`;
  }
  return parts[0];
}

function isInside(child: string, root: string): boolean {
  const rel = relative(root, child);
  return (
    rel === "" || (!rel.startsWith(`..${sep}`) && rel !== ".." && !rel.startsWith("/"))
  );
}

function forbiddenReason(specifier: string, importingFile: string): string | null {
  if (specifier.startsWith("node:") || specifier.startsWith("/")) {
    return null;
  }
  if (
    specifier.startsWith("./") ||
    specifier.startsWith("../") ||
    specifier === "." ||
    specifier === ".."
  ) {
    const resolved = resolve(dirname(importingFile), specifier);
    if (!isInside(resolved, SRC_ROOT)) {
      return "relative import escapes product src tree";
    }
    return null;
  }
  const package_ = packageName(specifier);
  if (package_.startsWith("@livekit/agents-plugin-")) {
    return "LiveKit Node provider plugin";
  }
  if (package_.startsWith("onnxruntime")) {
    return "ONNX inference runtime package (onnxruntime family)";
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
  if (lowered.startsWith("onnxruntime")) {
    return "ONNX inference runtime package (onnxruntime family)";
  }
  if (FORBIDDEN_PACKAGES[lowered] === true || lowered.startsWith("kokoro")) {
    return "STT/TTS/LLM/VAD provider package";
  }
  if (FORBIDDEN_PREFIXES.some((prefix) => lowered.startsWith(prefix))) {
    return "STT/TTS/LLM/VAD provider package";
  }
  return null;
}

function walkFiles(dir: string, shouldInclude: (path: string) => boolean): string[] {
  const found: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory() && SKIP_DIR_NAMES[entry.name] === true) {
      continue;
    }
    const full = join(dir, entry.name);
    if (entry.isDirectory()) {
      found.push(...walkFiles(full, shouldInclude));
    } else if (entry.isFile() && shouldInclude(full)) {
      found.push(full);
    }
  }
  return found.sort();
}

function productFiles(): string[] {
  return walkFiles(SRC_ROOT, (path) =>
    FILE_SUFFIXES.some((suffix) => path.endsWith(suffix)),
  );
}

function discoveredPackageJsons(): string[] {
  return walkFiles(REPO_ROOT, (path) => path.endsWith("package.json")).map((path) =>
    relative(REPO_ROOT, path).split(sep).join("/"),
  );
}

function importViolations(path: string): { count: number; violations: string[] } {
  const text = readFileSync(path, "utf8");
  const rel = relative(REPO_ROOT, path).split(sep).join("/");
  const violations: string[] = [];
  let count = 0;
  for (const match of text.matchAll(IMPORT_PATTERN)) {
    const specifier = match[1] ?? match[2] ?? "";
    count += 1;
    const line = text.slice(0, match.index).split("\n").length;
    const reason = forbiddenReason(specifier, path);
    if (reason) {
      violations.push(`${rel}:${line}: import ${specifier} (${reason})`);
    }
  }
  for (const match of text.matchAll(DYNAMIC_NONLITERAL_PATTERN)) {
    count += 1;
    const line = text.slice(0, match.index).split("\n").length;
    violations.push(
      `${rel}:${line}: dynamic import with non-literal specifier (fail closed)`,
    );
  }
  return { count, violations };
}

describe("avatar-only boundary (Node)", () => {
  it("product src has no provider imports", () => {
    expect(existsSync(SRC_ROOT)).toBe(true);
    const files = productFiles();
    expect(files.length).toBeGreaterThan(0);
    const violations: string[] = [];
    let importCount = 0;
    for (const file of files) {
      const result = importViolations(file);
      importCount += result.count;
      violations.push(...result.violations);
    }
    expect(importCount).toBeGreaterThan(0);
    expect(violations).toEqual([]);
  });

  it("discovered package.json files declare no provider dependencies", () => {
    const manifests = discoveredPackageJsons();
    expect(manifests).toEqual(EXPECTED_PACKAGE_JSONS);
    const violations: string[] = [];
    let nameCount = 0;
    for (const rel of manifests) {
      const manifest = JSON.parse(readFileSync(join(REPO_ROOT, rel), "utf8")) as Record<
        string,
        unknown
      >;
      const names: string[] = [];
      for (const field of [
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
      ]) {
        const group = manifest[field];
        if (group && typeof group === "object") {
          names.push(...Object.keys(group as Record<string, string>));
        }
      }
      nameCount += names.length;
      for (const name of names) {
        const reason = forbiddenDependencyReason(name);
        if (reason) {
          violations.push(`${rel}: ${name} (${reason})`);
        }
      }
    }
    expect(nameCount).toBeGreaterThan(0);
    expect(violations).toEqual([]);
  });

  it("declared dependencies match product src imports exactly", () => {
    const manifest = JSON.parse(
      readFileSync(
        join(REPO_ROOT, "nodejs/livekit-plugins-lingospeak/package.json"),
        "utf8",
      ),
    ) as {
      dependencies?: Record<string, string>;
      peerDependencies?: Record<string, string>;
    };
    // Runtime imports are satisfied by regular or peer dependencies; the
    // framework packages are peers so the app and the plugin share one
    // copy. Dev-only imports would belong in devDependencies, which this
    // product-src check deliberately does not count.
    const declared = [
      ...Object.keys(manifest.dependencies ?? {}),
      ...Object.keys(manifest.peerDependencies ?? {}),
    ].sort();
    const imported = new Set<string>();
    for (const file of productFiles()) {
      const text = readFileSync(file, "utf8");
      for (const match of text.matchAll(IMPORT_PATTERN)) {
        const specifier = match[1] ?? match[2] ?? "";
        if (
          specifier.startsWith("node:") ||
          specifier.startsWith("./") ||
          specifier.startsWith("../") ||
          specifier.startsWith("/")
        ) {
          continue;
        }
        imported.add(packageName(specifier));
      }
    }
    expect(declared).toEqual([...imported].sort());
  });

  it("provider lists are pinned", () => {
    for (const name of Object.keys(FORBIDDEN_PACKAGES)) {
      expect(forbiddenDependencyReason(name), name).not.toBeNull();
    }
    expect(forbiddenDependencyReason("@anthropic-ai/sdk")).not.toBeNull();
    expect(forbiddenDependencyReason("@mistralai/mistralai")).not.toBeNull();
    expect(forbiddenDependencyReason("@speechmatics/client")).not.toBeNull();
    expect(forbiddenDependencyReason("onnxruntime-silicon")).not.toBeNull();
    expect(forbiddenDependencyReason("onnxruntime-gpu")).not.toBeNull();
    expect(forbiddenDependencyReason("onnxruntime-directml")).not.toBeNull();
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
    expect(existsSync(join(REPO_ROOT, "nodejs/livekit-plugins-lingospeak/tests"))).toBe(
      true,
    );
    expect(existsSync(join(REPO_ROOT, "python/livekit-plugins-lingospeak/tests"))).toBe(
      true,
    );
  });
});

describe("forbiddenReason classifier cases", () => {
  const insideSrc = join(SRC_ROOT, "avatar-session.ts");

  it("flags provider specifiers per category", () => {
    const flagged = [
      "@anthropic-ai/sdk",
      "@google/genai",
      "@google-cloud/aiplatform",
      "@google-cloud/text-to-speech",
      "@livekit/agents-plugin-openai",
      "@mistralai/mistralai",
      "@deepgram/deepgram-sdk",
      "groq-sdk",
      "cohere-ai",
      "openai",
      "onnxruntime-node",
      "kokoro-js",
      "../outside-the-src-tree",
    ];
    for (const specifier of flagged) {
      expect(forbiddenReason(specifier, insideSrc), specifier).not.toBeNull();
    }
  });

  it("allows framework, builtin, and in-src relative specifiers", () => {
    const allowed = [
      "@livekit/agents",
      "@livekit/rtc-node",
      "node:fs",
      "node:events",
      "./constants.js",
      "./playback-rpc.js",
    ];
    for (const specifier of allowed) {
      expect(forbiddenReason(specifier, insideSrc), specifier).toBeNull();
    }
  });

  it("flags provider dependency names", () => {
    for (const name of [
      "@google/genai",
      "@google-cloud/speech",
      "groq-sdk",
      "cohere-ai",
    ]) {
      expect(forbiddenDependencyReason(name), name).not.toBeNull();
    }
    expect(forbiddenDependencyReason("@livekit/agents")).toBeNull();
  });
});
