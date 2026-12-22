# Contributing

Thanks for considering a contribution to the LingoSpeak LiveKit plugins.
This repository holds two packages on one shared version: the Python
package in `python/livekit-plugins-lingospeak` and the Node package in
`nodejs/livekit-plugins-lingospeak`. Use matching versions of the two
packages.

## Setup

Python (3.12 for the checks below; the packages themselves support
Python 3.11 or later):

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints-dev.txt -r python/livekit-plugins-lingospeak/requirements-dev.txt
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints.txt -e python/livekit-plugins-lingospeak
```

Node 22 or later, in `nodejs/livekit-plugins-lingospeak/`:

```sh
npm install
```

## Checks

Run the checks locally before opening a pull request. No check needs a
private service, a companion renderer program, or an avatar package:
cases that need those skip cleanly when their environment is unset.

```sh
# Python (from the repository root)
python3 scripts/sync_version.py --check
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/

# or both Python steps together:
# scripts/check.sh

# Node (in nodejs/livekit-plugins-lingospeak/)
npm run typecheck
npm test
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
