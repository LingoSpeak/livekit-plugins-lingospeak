/**
 * Single version source test (Node side).
 *
 * `version.py` is the only hand-edited version literal (hatch reads it for
 * the Python build). The Node surfaces in `package.json` and
 * `package-lock.json` are derived from it by `scripts/sync_version.py`.
 * This test fails when any surface differs from `version.py`.
 */
import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const NODE_DIR = join(REPO_ROOT, "nodejs/livekit-plugins-lingospeak");
const VERSION_PY = join(
  REPO_ROOT,
  "python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py",
);

function sourceVersion(): string {
  const match = /^__version__\s*=\s*"([^"]+)"/m.exec(readFileSync(VERSION_PY, "utf8"));
  expect(match, `no __version__ assignment in ${VERSION_PY}`).not.toBeNull();
  return match![1]!;
}

describe("single version source", () => {
  it("version.py is bare MAJOR.MINOR.PATCH", () => {
    expect(sourceVersion()).toMatch(/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/);
  });

  it("Node package.json and package-lock.json agree with version.py", () => {
    const version = sourceVersion();
    const manifest = JSON.parse(readFileSync(join(NODE_DIR, "package.json"), "utf8")) as {
      version: string;
    };
    const lock = JSON.parse(
      readFileSync(join(NODE_DIR, "package-lock.json"), "utf8"),
    ) as {
      version: string;
      packages: Record<string, { version: string }>;
    };
    expect(manifest.version).toBe(version);
    expect(lock.version).toBe(version);
    expect(lock.packages[""]!.version).toBe(version);
  });
});
