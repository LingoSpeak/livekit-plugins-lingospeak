# AGENTS.md

## Nothing stale is kept
Delete backups, archives, old footage, artifacts, test output, superseded documents, finished branches and unused code as soon as nothing uses them. Do this in the change that makes them obsolete, not later. Keep no fallback paths and no copies just in case; git history is enough. Before deleting, check that no code, test, script, running job or current plan uses it. Not stale: files in use, uncommitted work of others, and the rolling nightly copy of a live database.

## Descriptions

Descriptions say what the product does and never mention underlying
technologies: no Rust, engine, ONNX, or framework internals in description
text. This applies to README opening description paragraphs and package
metadata (`description` in `pyproject.toml` and `package.json`). Technical
body content (install steps, API, environment variables, helper binary
instructions) stays as-is.

See [README.md](README.md) for the product description.

## Checks (run locally)

Before pushing or merging, run the Python unit suite and the Node
checks in README.md "Checks (run locally)" and RELEASE.md (Python
3.12 + uv; Node >= 22 + npm). The compat workflow additionally checks
resolution against the newest published framework releases; it does
not replace the local checks.

## Offline quality gate (avatar-path PRs)

Every PR touching the avatar path must attach a passing
`lingospeak-eval gate offline --repo plugins --repo-root . --candidate-ref HEAD --baseline-ref origin/main`
verdict. Reviewers: do not approve an avatar-path PR without it, and
never accept a loosened band as a fix.
