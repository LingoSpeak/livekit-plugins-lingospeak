# AGENTS.md

## Nothing stale is kept
Delete backups, archives, old footage, artifacts, test output, superseded documents, finished branches and unused code as soon as nothing uses them. Do this in the change that makes them obsolete, not later. Keep no fallback paths and no copies just in case; git history is enough. Before deleting, check that no code, test, script, running job or current plan uses it. Not stale: files in use, uncommitted work of others, and the rolling nightly copy of a live database.

## Descriptions

Descriptions say what the product does and never mention underlying
technologies: no underlying-technology names (the banned list lives in
`python/livekit-plugins-lingospeak/tests/test_shipped_metadata.py`) or
framework internals in description
text. This applies to README opening description paragraphs and package
metadata (`description` in `pyproject.toml` and `package.json`). Technical
body content (install steps, API, environment variables, helper binary
instructions) stays as-is.

See [README.md](README.md) for the product description.

## Checks (run locally)

Before pushing or merging, run `bash scripts/check.sh` (both Python
packages, Python 3.12 + uv) and the Node checks in CONTRIBUTING.md
(`npm ci`, Node >= 22). GitHub Actions run the portable checks on
every pull request and push to `main` (`.github/workflows/ci.yml`:
Python 3.11 to 3.14 on Linux plus a macOS leg, Pipecat against its
tested release, Node on the LTS lines, built-package contents with
clean-environment installs, and the real-server suites). The daily
workflow additionally installs the published packages from PyPI and
npm and runs the checks against the newest framework releases; it
publishes nothing. `scripts/sync_version.py` derives the
Pipecat and Node versions; never edit them by hand.

## Offline quality gate (avatar-path PRs)

Maintainers additionally run an offline quality gate in their own
environment (corpus and tooling are not in this repository) for PRs
touching the avatar path, and attach its verdict to the PR. External
contributions run the portable checks above; reviewers do not accept a
loosened band as a fix.
