/**
 * Dependency advisory regression test.
 *
 * Moderate and low advisories affected a transitive dependency used only
 * by an upstream package's build-time checking (see SECURITY.md at the
 * repo root for the reachability note). The fix declared here is
 * exact-version install overrides, reflected in the lockfile: glob is
 * not overridden directly; the build tool that brings it in,
 * @livekit/throws-transformer, is pinned to the release that depends on
 * a fixed glob range. This test fails if the overrides are dropped, if
 * the lockfile resolves the affected packages back into a vulnerable
 * range, or if shipped source ever imports them.
 */
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const NODE_DIR = join(REPO_ROOT, "nodejs/livekit-plugins-lingospeak");
const SRC_DIR = join(NODE_DIR, "src");

// First fixed releases: glob >= 15.0.14, minimatch > 11.0.7. The glob
// floor is the later of its two fixed releases: one advisory covers
// ranges up to 15.0.4, the other everything below 15.0.14.
const FIXED_FROM: Record<string, [number, number, number]> = {
  glob: [15, 0, 14],
  minimatch: [11, 0, 8],
};

// The build tool that brings glob in, pinned to its first release that
// depends on a fixed glob range (glob ^15.0.1, resolving to >= 15.0.14).
const GLOB_TOOL = "@livekit/throws-transformer";
const GLOB_TOOL_MINIMUM: [number, number, number] = [0, 1, 9];

function parseVersion(version: string): [number, number, number] {
  const parts = version.split(".").map((part) => Number.parseInt(part, 10));
  expect(parts.every((part) => Number.isInteger(part) && part >= 0)).toBe(true);
  return [parts[0]!, parts[1]!, parts[2]!];
}

function atLeast(version: string, minimum: [number, number, number]): boolean {
  const actual = parseVersion(version);
  for (let i = 0; i < 3; i++) {
    if (actual[i]! !== minimum[i]!) return actual[i]! > minimum[i]!;
  }
  return true;
}

describe("advisory overrides", () => {
  it("package.json overrides pin the affected packages to fixed versions", () => {
    const manifest = JSON.parse(readFileSync(join(NODE_DIR, "package.json"), "utf8")) as {
      overrides?: Record<string, string>;
    };
    // glob carries no direct override: the tool that brings it in is
    // pinned instead, so the glob jump comes from that tool's own range.
    expect(
      manifest.overrides?.glob,
      "glob must not be overridden directly",
    ).toBeUndefined();
    const toolOverride = manifest.overrides?.[GLOB_TOOL];
    expect(toolOverride, `missing override for ${GLOB_TOOL}`).toBeDefined();
    expect(toolOverride).toMatch(/^\d+\.\d+\.\d+$/);
    expect(atLeast(toolOverride!, GLOB_TOOL_MINIMUM)).toBe(true);
    const override = manifest.overrides?.minimatch;
    expect(override, "missing override for minimatch").toBeDefined();
    expect(override).toMatch(/^\d+\.\d+\.\d+$/);
    expect(atLeast(override!, FIXED_FROM.minimatch!)).toBe(true);
  });

  it("package-lock.json resolves the affected packages out of the vulnerable ranges", () => {
    const lock = JSON.parse(
      readFileSync(join(NODE_DIR, "package-lock.json"), "utf8"),
    ) as {
      packages: Record<string, { version: string }>;
    };
    const manifest = JSON.parse(readFileSync(join(NODE_DIR, "package.json"), "utf8")) as {
      overrides?: Record<string, string>;
    };
    expect(manifest.overrides, "missing overrides object in package.json").toBeDefined();
    for (const [name, minimum] of Object.entries(FIXED_FROM)) {
      const resolved = lock.packages[`node_modules/${name}`]?.version;
      expect(resolved, `lockfile has no node_modules/${name}`).toBeDefined();
      expect(atLeast(resolved!, minimum)).toBe(true);
    }
    // Directly overridden packages resolve exactly to their override;
    // glob resolves through the pinned tool's own declared range.
    for (const name of ["minimatch", GLOB_TOOL]) {
      const resolved = lock.packages[`node_modules/${name}`]?.version;
      expect(resolved, `lockfile has no node_modules/${name}`).toBeDefined();
      expect(resolved).toBe(manifest.overrides![name]);
    }
  });

  it("no copy of the affected packages anywhere in the lockfile is in a vulnerable range", () => {
    const lock = JSON.parse(
      readFileSync(join(NODE_DIR, "package-lock.json"), "utf8"),
    ) as {
      packages: Record<string, { version: string }>;
    };
    // Nested copies (for example under an upstream package's own
    // node_modules) must be fixed too, not only the top-level entries.
    const entryPattern = /(?:^|\/)node_modules\/(glob|minimatch)$/;
    const found: Record<string, string[]> = {};
    for (const [path, entry] of Object.entries(lock.packages)) {
      const match = entryPattern.exec(path);
      if (!match) continue;
      const name = match[1]!;
      (found[name] ??= []).push(`${path}@${entry.version}`);
      expect(atLeast(entry.version, FIXED_FROM[name]!)).toBe(true);
    }
    for (const name of Object.keys(FIXED_FROM)) {
      expect(found[name]?.length, `lockfile has no copy of ${name}`).toBeGreaterThan(0);
    }
  });

  it("shipped source does not import the affected packages", () => {
    const files = readdirSync(SRC_DIR, { recursive: true, encoding: "utf8" }).filter(
      (name) => name.endsWith(".ts"),
    );
    expect(files.length).toBeGreaterThan(0);
    // Static, side-effect, subpath and dynamic forms alike: any specifier
    // that is the package or lives under it, however it is imported.
    const importPattern =
      /(?:\bfrom\s*|^\s*import\s+|\bimport\s*\(|\brequire\s*\()\s*["'](glob|minimatch)(\/[^"']*)?["']/gm;
    for (const file of files) {
      const text = readFileSync(join(SRC_DIR, file), "utf8");
      for (const match of text.matchAll(importPattern)) {
        throw new Error(`${file} imports ${match[1]}${match[2] ?? ""}`);
      }
    }
  });
});
