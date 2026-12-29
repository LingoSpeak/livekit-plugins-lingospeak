# Contributing

Thanks for considering a contribution to the LingoSpeak LiveKit plugins.
This repository holds three packages with one shared version in this
checkout (`scripts/sync_version.py` derives the Pipecat and Node versions
from the Python plugin's): the Python packages in
`python/livekit-plugins-lingospeak` and `python/pipecat-lingospeak`, and
the Node package in `nodejs/livekit-plugins-lingospeak`. Published
releases are on separate tracks (the two Python packages together, the
Node package independently on npm), so matching versions apply inside a
checkout.

## Setup

Python (3.12 for the checks below; the packages themselves support
Python 3.11 to 3.14):

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints-dev.txt -r python/livekit-plugins-lingospeak/requirements-dev.txt
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints.txt -e python/livekit-plugins-lingospeak
uv pip install --python .venv/bin/python "pipecat-ai==1.19.0" -e python/pipecat-lingospeak -r python/pipecat-lingospeak/requirements-dev.txt
```

Node 22 or later, in `nodejs/livekit-plugins-lingospeak/`:

```sh
npm ci
```

## Checks

Run the checks locally before opening a pull request. No check needs a
private service, a companion renderer program, or an avatar package:
cases that need those skip cleanly when their environment is unset.
GitHub Actions run the same portable checks on every pull request
and push to `main`, plus a daily canary against the newest
framework releases and the published packages.

```sh
# Python (from the repository root)
python3 scripts/sync_version.py --check
python3 scripts/check_metadata.py
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/pyright --pythonpath .venv/bin/python -p python/pipecat-lingospeak
.venv/bin/python -m pytest --import-mode=importlib python/livekit-plugins-lingospeak/tests python/pipecat-lingospeak/tests
.venv/bin/python scripts/check_wheel_import.py   # builds both wheels and imports them

# or all the Python steps together:
# bash scripts/check.sh

# Node (in nodejs/livekit-plugins-lingospeak/)
npm run typecheck
npm run lint
npm run format:check
npm test                 # or: npm run coverage
npm run build
npm pack --dry-run
```

The real-server suites are optional locally: the Python two-agent test
and the Node real-SFU test run only when a `livekit-server` binary is on
`PATH` or pointed to by `LIVEKIT_SERVER_BIN`, and skip otherwise.

## Pull requests

- Keep the change scoped to the package it affects, and keep the two
  packages' wire behaviour in step when a change touches the protocol.
- Describe what changed and how you verified it (commands run and
  results). Do not include credentials, tokens, or private deployment
  details in the pull request.
- Match the surrounding code style; the Python suite runs a type check
  and the Node suite runs `tsc` in strict mode.
- Version bumps and changelog entries are handled by the maintainers at
  release time; please do not bump versions in a pull request.

## Reporting issues

Open an issue with the package and version, your LiveKit Agents version,
and a minimal reproduction. For suspected vulnerabilities, follow
[SECURITY.md](SECURITY.md) instead of opening a public issue.

By contributing you agree that your contribution is licensed under the
MIT License that covers this repository. Please keep discussions kind
and on topic; see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
