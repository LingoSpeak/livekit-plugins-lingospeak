# Releasing livekit-plugins-lingospeak

Exact procedure for the next cut of this repository
(`LingoSpeak/livekit-plugins-lingospeak`), following the install and
development sections of the package READMEs in this repository. Anything
not directly evidenced in those sources or in the published `v0.1.0`
GitHub Release is marked `[INFERENCE]`. Publishing credentials are never
named here: use your own PyPI and npm credentials for Steps 7 and 8.

There is no release script in this repository. The local steps below
(the version commit and the Steps 2 and 3 builds for the hash
manifest) run by hand from a clean checkout. Publishing happens in
the tag run of `.github/workflows/release.yml` (Step 6): it rebuilds
the five package files, refuses any file whose hash differs from the
committed manifest, publishes the Node package to npm with
provenance, and attaches the five files to the GitHub release.
Step 7 then uploads the Python files from that same run.
`scripts/sync_version.py` derives and checks the Pipecat and Node
version surfaces from `version.py` (see "Single version source" below).

## Trusted publishing and the hash gate

`.github/workflows/release.yml` publishes on a `vX.Y.Z` tag. The npm
publish job uses npm trusted publishing with provenance (registered:
owner `LingoSpeak`, repository `livekit-plugins-lingospeak`, workflow
`release.yml`, environment `npm`); no npm credential is stored
anywhere, and no token is set in the publish environment. PyPI
trusted publishing is not registered yet (same owner, repository,
workflow, and environment `pypi`, for both Python projects), so the
workflow's PyPI publish jobs stay gated by the repository variable
`TRUSTED_PUBLISHING_READY` and are skipped; the PyPI files are
uploaded separately in Step 7 from the exact files the workflow
built. The owner registers the PyPI trusted publishers once, after
which the variable is set to `true` and the workflow publishes to
PyPI itself. The workflow builds the same wheels, sdists and Node
tarball as the steps below, verifies that the tag equals
`version.py`, and attaches the files to the GitHub release. Compiled
helper programs are never attached to a release.

Hash gate, before the tag: build the five package files locally
(Steps 2 and 3) with timestamps fixed to epoch 1798588800
(`SOURCE_DATE_EPOCH=1798588800` for the Python builds, every package
file's mtime set to that epoch before building or packing, Node
pinned to 22.24.0 for the pack), inspect the files, and commit their
SHA-256 list as `.github/release-hashes/v<VERSION>.sha256`
(comments start with `#`). That manifest file is not shipped in any
package. In the tag run, each build job rebuilds with the same fixed
timestamps and refuses to continue unless every built file's hash
matches the manifest; the publish jobs then publish only the files
built in that same run. A mismatch publishes nothing.

## Artifacts in one cut

| Artifact | Built from | Naming |
| --- | --- | --- |
| Python wheel | `python/livekit-plugins-lingospeak/` | `livekit_plugins_lingospeak-<VERSION>-py3-none-any.whl` |
| Python sdist | `python/livekit-plugins-lingospeak/` | `livekit_plugins_lingospeak-<VERSION>.tar.gz` |
| Pipecat wheel and sdist | `python/pipecat-lingospeak/` | `pipecat_lingospeak-<VERSION>-py3-none-any.whl`, `pipecat_lingospeak-<VERSION>.tar.gz` |
| macOS helper tarball | the renderer program's repository, its macOS helper build script at the recorded runtime commit | `lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz` |
| Linux helper tarball | the renderer program's repository, its Linux helper build script run in a Linux container at the recorded runtime commit | `lingospeak-avatar-helper-<HELPER_VERSION>-linux-x86_64.tar.gz` |
| Node tarball | `nodejs/livekit-plugins-lingospeak/` via `npm pack`; attached to the GitHub Release and published to npm (Step 8) | `@lingospeak/livekit-plugin-lingospeak` scoped tarball name from `npm pack` |
| `SHA256SUMS` | hashes of the exact files above | `SHA256SUMS` |

`<HELPER_VERSION>` is the renderer program version at the recorded
runtime commit; it differs from the plugin `<VERSION>` on most cuts.
`<VERSION>` is the bare SemVer string with no `v` prefix;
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
python3 scripts/sync_version.py           # sync Pipecat and Node from version.py
python3 scripts/sync_version.py --check   # exit 1 if any surface differs
```

The script syncs `python/pipecat-lingospeak/lingospeak_pipecat/version.py`,
`nodejs/livekit-plugins-lingospeak/package.json`
(`"version"`) and both root-package versions in
`nodejs/livekit-plugins-lingospeak/package-lock.json` (top-level and
`packages[""]`). Never hand-edit those versions: bump `version.py`,
run the sync script in the same commit, and commit the derived files.
The Python test `tests/test_version_sync.py` and the Node test
`tests/version-sync.test.ts` fail when the surfaces disagree, as does
`scripts/sync_version.py --check`.

Cut rules: a minor release bumps `MINOR` and resets
`PATCH` to `0` (e.g. `0.1.0` -> `0.2.0`); only minor versions are tagged.
Corrective patch exception: if a published minor is defective, fix forward
on the same minor line, the fix commit's `PATCH` bump becomes the release
(`v0.1.1`), and the defective release is marked superseded.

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

Gates that must be green before building (package
README Development sections):

```sh
python3 scripts/sync_version.py --check   # all versions must agree with version.py

# Python (from the repository root, per DEVELOPMENT.md beside the
# Python README; constraints pin the plugin tree, constraints-dev pins
# the test tooling tree)
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints-dev.txt -r python/livekit-plugins-lingospeak/requirements-dev.txt
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints.txt -e python/livekit-plugins-lingospeak
uv pip install --python .venv/bin/python "pipecat-ai==1.19.0" -e python/pipecat-lingospeak -r python/pipecat-lingospeak/requirements-dev.txt
.venv/bin/python scripts/check_metadata.py
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/pyright --pythonpath .venv/bin/python -p python/pipecat-lingospeak
.venv/bin/python -m pytest --import-mode=importlib python/livekit-plugins-lingospeak/tests python/pipecat-lingospeak/tests
.venv/bin/python scripts/check_wheel_import.py

# Node (nodejs/livekit-plugins-lingospeak/)
npm ci                            # exact tree from package-lock.json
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
record the runtime commit, the exact build command, and compiler version this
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

With `uv` venvs as in the Python README:

```sh
BUILD_VENV="$(mktemp -d)/venv"
uv venv --python 3.12 "$BUILD_VENV"
uv pip install --python "$BUILD_VENV/bin/python" build==1.6.1 twine==7.0.0
cd python/livekit-plugins-lingospeak
"$BUILD_VENV/bin/python" -m build --outdir dist   # wheel + sdist; version dynamic from version.py via hatch
"$BUILD_VENV/bin/twine" check dist/*
cd ../pipecat-lingospeak
"$BUILD_VENV/bin/python" -m build --outdir dist
"$BUILD_VENV/bin/twine" check dist/*
cd ../../..   # back at the repository root
```

Contents proof (must hold before hashing): the LiveKit wheel contains
`livekit/plugins/lingospeak/` plus the license file under `.dist-info/`;
its sdist contains `livekit/`, `LICENSE` and `README.md` at its root
(`pyproject.toml` `[tool.hatch.build.targets.sdist] include`). The
Pipecat wheel contains `lingospeak_pipecat/` plus dist-info and license;
its sdist adds the example bot, `README.md` and `pyproject.toml`. List
all four and eyeball them:

```sh
"$BUILD_VENV/bin/python" -c "import zipfile; print('\n'.join(zipfile.ZipFile('python/livekit-plugins-lingospeak/dist/livekit_plugins_lingospeak-<VERSION>-py3-none-any.whl').namelist()))"
tar -tzf python/livekit-plugins-lingospeak/dist/livekit_plugins_lingospeak-<VERSION>.tar.gz
"$BUILD_VENV/bin/python" -c "import zipfile; print('\n'.join(zipfile.ZipFile('python/pipecat-lingospeak/dist/pipecat_lingospeak-<VERSION>-py3-none-any.whl').namelist()))"
tar -tzf python/pipecat-lingospeak/dist/pipecat_lingospeak-<VERSION>.tar.gz
```

Clean-install verification in a second temp venv
(wheel only, never the sdist):

```sh
VERIFY_VENV="$(mktemp -d)/venv"
uv venv --python 3.12 "$VERIFY_VENV"
uv pip install --python "$VERIFY_VENV/bin/python" python/livekit-plugins-lingospeak/dist/livekit_plugins_lingospeak-<VERSION>-py3-none-any.whl
"$VERIFY_VENV/bin/python" -c "import livekit.plugins.lingospeak; print(livekit.plugins.lingospeak.__version__)"
```

Expected: the import succeeds and prints `<VERSION>`. Any failure stops
the release: fix forward on `main`, new version commit, restart here.
Never edit `dist/` by hand. The optional live-SFU smoke
(`tests/live_integration.py`, see DEVELOPMENT.md) needs your own
LiveKit credentials in the environment names the script reads (see its
docstring), `LIVEKIT_URL` or `--url`, and an explicit
`--env-mode local|dev`; values are never printed.

## Step 3: Node tarball (temp consumer proof)

```sh
cd nodejs/livekit-plugins-lingospeak
npm pack --dry-run                # file list must be dist + package.json + README.md + LICENSE only; a leak fails the release
npm pack                          # produces the scoped .tgz in this directory
mkdir -p /tmp/node-consumer && cd /tmp/node-consumer
npm init -y && npm install <PLUGIN>/nodejs/livekit-plugins-lingospeak/lingospeak-livekit-plugin-lingospeak-<VERSION>.tgz
node -e "import('@lingospeak/livekit-plugin-lingospeak').then(() => console.log('import ok'))"
```

(npm derives the tarball filename
`lingospeak-livekit-plugin-lingospeak-<VERSION>.tgz` from the scoped name.)

## Step 4: helper tarballs (macOS universal and Linux x86_64, from RUNTIME_COMMIT)

The helper source is the companion renderer program in the maintainer's
runtime checkout (length-prefixed stdio subprocess protocol; the
Python package never downloads or embeds it, per the Python README).

macOS (local, shipped script, no feature flags):

```sh
cd <RUNTIME>                      # runtime checkout at RUNTIME_COMMIT
git rev-parse HEAD                # must equal recorded RUNTIME_COMMIT
scripts/build-helper-macos.sh
lipo -archs dist-macos-helper/lingospeak-avatar-helper   # must list both: arm64 x86_64
shasum -a 256 dist-macos-helper/lingospeak-avatar-helper  # record: inner binary SHA-256
tar -czf lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz -C dist-macos-helper lingospeak-avatar-helper
tar -tzf lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz   # exactly one entry: lingospeak-avatar-helper
```

The script builds both Apple targets with a plain release build
(no `--features` flags) and lipo-merges them into one universal binary.

Linux (inside a Debian trixie container, so no build host is needed;
the script header lists the apt packages it needs):

```sh
# in a trixie container with the runtime checkout mounted at /work:
# apt-get install -y --no-install-recommends <the packages the script header lists>
cd /work
scripts/build-helper-linux.sh
tar -czf lingospeak-avatar-helper-<HELPER_VERSION>-linux-x86_64.tar.gz -C dist-linux-helper lingospeak-avatar-helper
tar -tzf lingospeak-avatar-helper-<HELPER_VERSION>-linux-x86_64.tar.gz   # exactly one entry: lingospeak-avatar-helper
# smoke: the staged binary with --help prints its usage line and exits 1
```

The linux script stages `dist-linux-helper/lingospeak-avatar-helper`
plus its `.sha256`; record that inner SHA-256 the same way.

## Step 5: hash recording

Hash the exact files that will be attached — never rebuild after this point:

```sh
shasum -a 256 python/livekit-plugins-lingospeak/dist/* \
  python/pipecat-lingospeak/dist/* \
  <path-to>/lingospeak-avatar-helper-<HELPER_VERSION>-macos-universal.tar.gz \
  <path-to>/lingospeak-avatar-helper-<HELPER_VERSION>-linux-x86_64.tar.gz \
  <path-to>/lingospeak-livekit-plugin-lingospeak-<VERSION>.tgz | tee SHA256SUMS
```

`[INFERENCE: extending the `shasum dist/* | tee SHA256SUMS` recipe to the
helper and Node tarballs; v0.1.0 recorded all three hashes (and the inner
binary hash) in its release notes instead of shipping a SHA256SUMS asset.]`
Record alongside: `BUILD_COMMIT`, `RUNTIME_COMMIT`, the helper binary
SHA-256 from Step 4, and each artifact's byte size.

## Step 6: tag and GitHub Release

Create the release and its tag in one step, aimed at the release
commit, with no file arguments:

```sh
gh release create v<VERSION> --repo LingoSpeak/livekit-plugins-lingospeak \
  --target "$BUILD_COMMIT" \
  --title "livekit-plugins-lingospeak v<VERSION>" \
  --notes-file release-notes-v<VERSION>.md
gh release view v<VERSION> --repo LingoSpeak/livekit-plugins-lingospeak --json tagName,targetCommitish
```

`--target` must resolve to `BUILD_COMMIT` (check `targetCommitish`
in the output). Creating the release creates the `v<VERSION>` tag
and starts the release workflow on it. The workflow rebuilds the
five package files with the same fixed timestamps as Steps 2 and 3,
refuses to publish any file whose SHA-256 differs from
`.github/release-hashes/v<VERSION>.sha256`, publishes the Node
tarball to npm with provenance, and attaches exactly the five
manifest files to this release. No local files are attached by
hand, and compiled helper programs are never attached. A hash
mismatch fails the run and publishes nothing; the tag is never
moved or reused, so fix forward with a new version (Step 9).

Release notes must contain: changes since the previous tag; the
five artifact names; `BUILD_COMMIT`; platforms and known non-goals;
a Supersedes line if this replaces a defective release. After the
run succeeds, re-download the run artifacts and re-hash them
against the manifest before Step 7.

## Step 7: PyPI publish

PyPI trusted publishing is not registered yet, so the workflow's
PyPI jobs are skipped and the Python files are uploaded here from
the exact files the tag run built, with no rebuild. Download the
run artifacts and re-verify every hash against the manifest first;
any mismatch stops the release. Then upload one package at a
time, pipecat first, using your own PyPI API token (never
committed or printed), and compare the registry digests before
the next, so a refusal on the second leaves the first cleanly
published and named:

```sh
gh run download <RUN_ID> --repo LingoSpeak/livekit-plugins-lingospeak --dir /tmp/run-artifacts
# re-hash every file under /tmp/run-artifacts and diff against
# .github/release-hashes/v<VERSION>.sha256; stop on any difference
TWINE_USERNAME=__token__ TWINE_PASSWORD=<your PyPI API token> \
  "$BUILD_VENV/bin/twine" upload /tmp/run-artifacts/pypi-pipecat/*
# verify: the sha256 digests at
# https://pypi.org/pypi/pipecat-lingospeak/<VERSION>/json match the manifest
TWINE_USERNAME=__token__ TWINE_PASSWORD=<your PyPI API token> \
  "$BUILD_VENV/bin/twine" upload /tmp/run-artifacts/pypi-livekit/*
# verify: the sha256 digests at
# https://pypi.org/pypi/livekit-plugins-lingospeak/<VERSION>/json match the manifest
```

Then verify from a clean venv: `pip install livekit-plugins-lingospeak==<VERSION>`
and import prints `<VERSION>`; likewise for `pipecat-lingospeak`.

## Step 8: npm publish

Fallback only: the normal route is the release workflow's trusted
publish of the recorded tarball (no stored credential). To publish
by hand instead, publish the recorded tarball under the scoped name
`@lingospeak/livekit-plugin-lingospeak` (already the name in
`package.json`), using your own npm credentials. With a token in
`NODE_AUTH_TOKEN`, npm reads it only through an `.npmrc` mapping —
create one in the publish directory (never commit a real token):

```sh
printf '//registry.npmjs.org/:_authToken=${NODE_AUTH_TOKEN}\n' > .npmrc
npm publish --access public <tarball>
```

Verify with a clean consumer install from the registry. Never publish
under both the scoped and unscoped names.

## Step 9: corrective releases

Defective release -> fix forward on `main`, bump `PATCH` in `version.py`
and run `python3 scripts/sync_version.py` to derive the Node versions,
rerun Steps 1-8 as the next `vX.Y.Z`.
The defective release stays published, gains a "superseded by" line, and
its tag is never moved.
