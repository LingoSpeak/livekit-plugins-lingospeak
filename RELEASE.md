# Releasing livekit-plugins-lingospeak

Exact procedure for the next cut of this repository
(`LingoSpeak/livekit-plugins-lingospeak`). It consolidates the only existing
runbooks: `lingospeak-ai/docs/RELEASES.md` sections 5 and 7 (programme policy,
read-only reference) and the install/development sections of the package
READMEs in this repository. Anything not directly evidenced in those sources
or in the published `v0.1.0` GitHub Release is marked `[INFERENCE]`.

There is no release script in this repository. Every release step below
is run by hand from a clean checkout; the compat workflow
(`.github/workflows/compat.yml`) separately checks resolution against
the newest published framework releases, and does not publish anything.
`scripts/sync_version.py` derives and checks the Node version surfaces
from `version.py` (see "Single version source" below).

## Artifacts in one cut

| Artifact | Built from | Naming |
| --- | --- | --- |
| Python wheel | `python/livekit-plugins-lingospeak/` | `livekit_plugins_lingospeak-<VERSION>-py3-none-any.whl` |
| Python sdist | `python/livekit-plugins-lingospeak/` | `livekit_plugins_lingospeak-<VERSION>.tar.gz` |
| macOS helper tarball | `lingospeak-runtime` `scripts/build-helper-macos.sh` at the helper tag commit | `lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz` |
| Linux helper tarball | `lingospeak-runtime` `scripts/build-helper-linux-<build-host>.sh <HELPER_VERSION>` (linux helper build script; remote build host, from the helper tag) | `lingospeak-avatar-helper-linux-x86_64.tar.gz` |
| Node tarball | `nodejs/livekit-plugins-lingospeak/` via `npm pack`; attached to the GitHub Release and published to npm (Step 8) | `@lingospeak/livekit-plugin-lingospeak` scoped tarball name from `npm pack` |
| `SHA256SUMS` | hashes of the exact files above | `SHA256SUMS` |

`<HELPER_VERSION>` is the runtime workspace version at the helper tag; it
differs from the plugin `<VERSION>` on most cuts. `<VERSION>` is the bare
SemVer string with no `v` prefix (RELEASES.md §2);
the `v` belongs only to the tag and release name. The `v0.1.0` cut shipped
the wheel, sdist and helper tarball with recorded sizes and SHA-256 hashes in
its release notes; the Node package did not exist in that cut.

## Single version source (one hand-edited literal)

There is exactly one hand-edited version literal:
`python/livekit-plugins-lingospeak/livekit/plugins/lingospeak/version.py`
— `__version__ = "<VERSION>"`, bare `MAJOR.MINOR.PATCH` with no `v` prefix.
`pyproject.toml` declares `dynamic = ["version"]` and hatch reads this
file, so there is no literal version in `pyproject.toml`.

Every other version surface is derived from `version.py` by
`scripts/sync_version.py` (stdlib only, run from the repository root):

```sh
python3 scripts/sync_version.py           # sync Node surfaces from version.py
python3 scripts/sync_version.py --check   # exit 1 if any surface differs
```

The script syncs `nodejs/livekit-plugins-lingospeak/package.json`
(`"version"`) and both root-package versions in
`nodejs/livekit-plugins-lingospeak/package-lock.json` (top-level and
`packages[""]`). Never hand-edit those Node versions: bump `version.py`,
run the sync script in the same commit, and commit the derived files.
The Python test `tests/test_version_sync.py` and the Node test
`tests/version-sync.test.ts` fail when the surfaces disagree, as does
`scripts/sync_version.py --check`.

Cut rules (RELEASES.md §2): a minor release bumps `MINOR` and resets
`PATCH` to `0` (e.g. `0.1.0` -> `0.2.0`); only minor versions are tagged.
Corrective patch exception: if a published minor is defective, fix forward
on the same minor line, the fix commit's `PATCH` bump becomes the release
(`v0.1.1`), and the defective release is marked superseded (§5.7/§2).

**Never reuse a tag.** Tags are never moved, deleted, or re-tagged with
different content. `v0.1.0` in particular must never be reused.

## Dependency pinning

Direct Python dependencies declare supported ranges in `pyproject.toml`
(`livekit-agents>=1.9.2,<2`, `livekit>=1.2.1,<2`), so an end-user install
resolves beside whatever current release the customer's own agent stack
already carries instead of forcing that stack back to one exact version.
The build backend is exact-pinned there (`hatchling==...`), and every
transitive version is pinned in
`python/livekit-plugins-lingospeak/constraints.txt` (not shipped). The
plugin install in the preflight, test and audit environments resolves
with `-c constraints.txt`, so the plugin tree under test is the pinned
tree. Test tooling (`pytest`, `pyright`, `build`, `twine`) is exact-pinned
in `requirements-dev.txt`, and `constraints-dev.txt` pins its transitive
versions too, compiled against `constraints.txt` so shared packages keep
the plugin-tree versions. The Step 2 build venv likewise installs only
exact-pinned `build`/`twine`; the wheel build itself uses the backend
pinned in `pyproject.toml` in its isolated environment. Regenerate the
constraints after changing a direct range or a tooling pin, from
`python/livekit-plugins-lingospeak/`:

```sh
uv pip compile pyproject.toml --universal -o constraints.txt
uv pip compile requirements-dev.txt --universal --python-version 3.11 -c constraints.txt -o constraints-dev.txt
```

End-user installs still resolve from the direct ranges alone; the
constraints file governs this repository's own environments only. The
Node package likewise declares its two framework dependencies as peer
ranges (`@livekit/agents` `^1.11.0`, `@livekit/rtc-node` `^1.2.4`) so the
app and the plugin share one copy; its own development tree stays
exact-pinned through `devDependencies` and `package-lock.json` (`npm ci`).

## Preflight

```sh
cd <PLUGIN>                       # fresh clone or the main checkout, on main
git fetch origin && git checkout main && git pull --ff-only
git status --porcelain            # must be empty
git tag -l                        # confirm v<VERSION> does not already exist
git rev-parse HEAD                # record as BUILD_COMMIT (after the version commit, below)
gh release view v<VERSION> --repo LingoSpeak/livekit-plugins-lingospeak   # must fail: not yet published
```

Gates that must be green before building (RELEASES.md §5.1, §7.3; package
README Development sections):

```sh
python3 scripts/sync_version.py --check   # Node versions must agree with version.py

# Python (from the repository root, per DEVELOPMENT.md beside the
# Python README; constraints pin the plugin tree, constraints-dev pins
# the test tooling tree)
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints-dev.txt -r python/livekit-plugins-lingospeak/requirements-dev.txt
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints.txt -e python/livekit-plugins-lingospeak
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/

# Node (nodejs/livekit-plugins-lingospeak/)
npm install                       # exact devDependency pins in package.json
npm run typecheck                 # tsc --noEmit, src + tests
npm test                          # vitest run
npm run build                     # tsc -> dist/
npm pack --dry-run                # tarball allowlist: dist, README.md, LICENSE (+ package.json)
```

`bash scripts/check.sh` runs the Python gates above plus the offline
quality gate for the plugins surface (the Node legs above stay manual).
The gate needs its corpus and environment configured as listed at the
top of `scripts/check.sh`, and it fails closed in preflight, naming
each missing item, when they are not.

Record the runtime commit the helper will be built from:
`git -C <RUNTIME> rev-parse HEAD` -> `RUNTIME_COMMIT`. The `v0.1.0` notes
record the runtime commit, the exact build command, and rustc version this
way.

## Step 1: version commit

Edit only `version.py` to `<VERSION>`, run
`python3 scripts/sync_version.py` to derive the Node `package.json` and
`package-lock.json` versions, verify with
`python3 scripts/sync_version.py --check`, run the gates again, and
commit on `main` as the release-prep commit. That commit is
`BUILD_COMMIT`. Nothing is built before this commit exists, and nothing is
rebuilt after tagging.

## Step 2: Python wheel + sdist (temp venv, from BUILD_COMMIT)

Per RELEASES.md §5.3, with `uv` venvs as in the Python README:

```sh
BUILD_VENV="$(mktemp -d)/venv"
uv venv --python 3.12 "$BUILD_VENV"
uv pip install --python "$BUILD_VENV/bin/python" build==1.6.1 twine==7.0.0
cd python/livekit-plugins-lingospeak
"$BUILD_VENV/bin/python" -m build --outdir dist   # wheel + sdist; version dynamic from version.py via hatch
"$BUILD_VENV/bin/twine" check dist/*
```

Contents proof (must hold before hashing): the wheel contains
`livekit/plugins/lingospeak/` plus the license file under `.dist-info/`;
the sdist contains `livekit/`, `LICENSE` and `README.md` at its root
(`pyproject.toml` `[tool.hatch.build.targets.sdist] include`). List both
and eyeball them:

```sh
"$BUILD_VENV/bin/python" -c "import zipfile; print('\n'.join(zipfile.ZipFile('dist/livekit_plugins_lingospeak-<VERSION>-py3-none-any.whl').namelist()))"
tar -tzf dist/livekit_plugins_lingospeak-<VERSION>.tar.gz
```

Clean-install verification in a second temp venv (RELEASES.md §5.4,
wheel only, never the sdist):

```sh
VERIFY_VENV="$(mktemp -d)/venv"
uv venv --python 3.12 "$VERIFY_VENV"
uv pip install --python "$VERIFY_VENV/bin/python" python/livekit-plugins-lingospeak/dist/livekit_plugins_lingospeak-<VERSION>-py3-none-any.whl
"$VERIFY_VENV/bin/python" -c "import livekit.plugins.lingospeak; print(livekit.plugins.lingospeak.__version__)"
```

Expected: the import succeeds and prints `<VERSION>`. Any failure stops
the release: fix forward on `main`, new version commit, restart here.
Never edit `dist/` by hand. The optional live-SFU smoke
(`tests/live_integration.py`, see DEVELOPMENT.md) needs
server-minted credentials by name via Fort (`LIVEKIT_URL` or `--url`,
an explicit `--env-mode local|dev`, and the dev-scoped
`LSW_DEV_LIVEKIT_AGENT_API_KEY`, `LSW_DEV_LIVEKIT_AGENT_API_SECRET`,
`LSW_DEV_LIVEKIT_API_KEY`, `LSW_DEV_LIVEKIT_API_SECRET`); values are
never printed
`[INFERENCE: RELEASES.md §5.4 describes a scaffolded smoke module behind the
same Fort-name pattern; the concrete entry point is the README's
`live_integration.py`]`.

## Step 3: Node tarball (temp consumer proof)

```sh
cd nodejs/livekit-plugins-lingospeak
npm pack --dry-run                # file list must be dist + package.json + README.md + LICENSE only; a leak fails the release
npm pack                          # produces the scoped .tgz in this directory
mkdir -p /tmp/node-consumer && cd /tmp/node-consumer
npm init -y && npm install <PLUGIN>/nodejs/livekit-plugins-lingospeak/lingospeak-livekit-plugin-lingospeak-<VERSION>.tgz
node -e "import('@lingospeak/livekit-plugin-lingospeak').then(() => console.log('import ok'))"
```

(Pattern from RELEASES.md §7.3 steps 2-3, paths adjusted to this
repository's `nodejs/` layout; npm derives the tarball filename
`lingospeak-livekit-plugin-lingospeak-<VERSION>.tgz` from the scoped name.)

## Step 4: helper tarballs (macOS universal and Linux x86_64, from RUNTIME_COMMIT)

The helper source is `crates/lingospeak-avatar/src/bin/lingospeak-avatar-helper.rs`
in `lingospeak-runtime` (length-prefixed stdio subprocess protocol; the
Python package never downloads or embeds it, per the Python README).

macOS (local, shipped script, no feature flags):

```sh
cd <RUNTIME>                      # lingospeak-runtime checkout at RUNTIME_COMMIT
git rev-parse HEAD                # must equal recorded RUNTIME_COMMIT
/tmp/lingospeak-quiet-run scripts/build-helper-macos.sh
lipo -archs dist-macos-helper/lingospeak-avatar-helper   # must list both: arm64 x86_64
shasum -a 256 dist-macos-helper/lingospeak-avatar-helper  # record: inner binary SHA-256
tar -czf lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz -C dist-macos-helper lingospeak-avatar-helper
tar -tzf lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz   # exactly one entry: lingospeak-avatar-helper
```

The script builds both Apple targets with plain `cargo build --release`
(no `--features` flags) and lipo-merges them into one universal binary.

Linux (remote build host, from the helper tag, so the tag must exist
before this step):

```sh
cd <RUNTIME>
/tmp/lingospeak-quiet-run scripts/build-helper-linux-<build-host>.sh <HELPER_VERSION>
tar -czf lingospeak-avatar-helper-linux-x86_64.tar.gz -C dist-linux-helper lingospeak-avatar-helper
tar -tzf lingospeak-avatar-helper-linux-x86_64.tar.gz   # exactly one entry: lingospeak-avatar-helper
```

The linux helper build script builds from the `helper-<HELPER_VERSION>`
tag archive in a throwaway container on the build host and stages
`dist-linux-helper/lingospeak-avatar-helper` plus its `.sha256`; record
that inner SHA-256 the same way. Report its BUILD_START/END, MIN_AVAIL_G,
IMAGE_DIGEST and CLEANUP_OK lines to the build host owner (the script
header owns that contract).

## Step 5: hash recording

Hash the exact files that will be attached — never rebuild after this point
(RELEASES.md §5.3/§5.5):

```sh
cd python/livekit-plugins-lingospeak
shasum -a 256 dist/* <path-to>/lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz \
  <path-to>/lingospeak-avatar-helper-linux-x86_64.tar.gz \
  <path-to>/lingospeak-livekit-plugin-lingospeak-<VERSION>.tgz | tee SHA256SUMS
```

`[INFERENCE: extending the §5.3 `shasum dist/* | tee SHA256SUMS` recipe to the
helper and Node tarballs; v0.1.0 recorded all three hashes (and the inner
binary hash) in its release notes instead of shipping a SHA256SUMS asset.]`
Record alongside: `BUILD_COMMIT`, `RUNTIME_COMMIT`, the helper binary
SHA-256 from Step 4, and each artifact's byte size.

## Step 6: tag and GitHub Release

```sh
TAGOBJ=$(gh api repos/LingoSpeak/livekit-plugins-lingospeak/git/tags -X POST -f tag=v<VERSION> -f type=commit -f object="$BUILD_COMMIT" -f message="livekit-plugins-lingospeak v<VERSION>" --jq .object.sha)
gh api repos/LingoSpeak/livekit-plugins-lingospeak/git/refs -X POST -f ref=refs/tags/v<VERSION> -f sha="$TAGOBJ"
gh api repos/LingoSpeak/livekit-plugins-lingospeak/git/refs/tags/v<VERSION>   # deref must resolve to BUILD_COMMIT
gh release create v<VERSION> --repo LingoSpeak/livekit-plugins-lingospeak \
  --title "livekit-plugins-lingospeak v<VERSION>" \
  --notes-file release-notes-v<VERSION>.md \
  python/livekit-plugins-lingospeak/dist/* \
  lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz \
  lingospeak-avatar-helper-linux-x86_64.tar.gz \
  lingospeak-livekit-plugin-lingospeak-<VERSION>.tgz SHA256SUMS
gh release view v<VERSION> --repo LingoSpeak/livekit-plugins-lingospeak --json tagName,assets,targetCommitish
```

Tag form: the published `v0.1.0` is an annotated tag (tag object at the
release commit) even though RELEASES.md §5.5 shows a bare `git tag`; this
runbook follows the `v0.1.0` precedent. Release notes must contain
(RELEASES.md §6): changes since the previous tag; artifact names, sizes
and SHA-256 for every asset (including the inner helper binary hash);
`BUILD_COMMIT` and `RUNTIME_COMMIT`; platforms/slices (e.g. "macOS, arm64 +
x86_64 helper") and known non-goals; a Supersedes line if this replaces a
defective release. After creating the release, re-download one asset and
re-hash it against `SHA256SUMS` before announcing (RELEASES.md §5.5). If
release creation fails after the tag is pushed, do not move or delete the
tag; fix the release creation instead `[INFERENCE]`.

## Step 7: PyPI publish (Fort-gated by key name)

PyPI publish runs last in the cut, through Fort by key name
(`PYPI_API_TOKEN`, name only, never value), uploading the recorded
assets with no rebuild (RELEASES.md §5.6):

```sh
fort run --repo lingospeak-web --env prod --keys PYPI_API_TOKEN --mode env -- \
  sh -c 'TWINE_USERNAME=__token__ TWINE_PASSWORD="$PYPI_API_TOKEN" \
         "$BUILD_VENV/bin/twine" upload dist/*'
```

(Verbatim pattern from RELEASES.md §5.6, path-adjusted.) Then verify from a
clean venv: `pip install livekit-plugins-lingospeak==<VERSION>` and import
prints `<VERSION>`.

## Step 8: npm publish (Fort-gated by key name)

npm publish runs last in the cut, through Fort by key name (`NPM_TOKEN`,
name only, never value; RELEASES.md §7.3 step 5). Confirm the scoped name
`@lingospeak/livekit-plugin-lingospeak`
(§7.1 preferred path; already the name in `package.json`), then publish the
recorded tarball:

```sh
fort run --repo lingospeak-web --env prod --keys NPM_TOKEN --mode env -- \
  sh -c 'NODE_AUTH_TOKEN="$NPM_TOKEN" npm publish --access public <tarball>'
```

`[INFERENCE: the `NODE_AUTH_TOKEN` mapping and publishing the packed tarball
directly; RELEASES.md §7.3 shows bare `npm publish --access public` behind
the Fort gate without naming the env mapping.]` Verify with a clean
consumer install from the registry. Never publish under both the scoped
and unscoped names.

## Step 9: corrective releases

Defective release -> fix forward on `main`, bump `PATCH` in `version.py`
and run `python3 scripts/sync_version.py` to derive the Node versions,
rerun Steps 1-8 as the next `vX.Y.Z`.
The defective release stays published, gains a "superseded by" line, and
its tag is never moved (RELEASES.md §5.7, §2).
