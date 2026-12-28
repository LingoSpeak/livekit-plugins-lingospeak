# Development (repository only, not shipped)

Contributor setup, live-test instructions and test-tooling pins for this
repository. This file is not included in the wheel or sdist; the shipped
`README.md` is the customer-facing install and usage guide.

## Setup

From the repository root:

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints-dev.txt -r python/livekit-plugins-lingospeak/requirements-dev.txt
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints.txt -e python/livekit-plugins-lingospeak
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/
```

`bash scripts/check.sh` runs the version-surface check, the type check
and the test suite above, then the offline quality gate for this
surface. The gate renders the pinned corpus clip at a candidate ref and
a baseline ref, so commit before running it. It needs the corpus,
avatar package, encoder resource and runtime checkout named by the
environment variables listed at the top of `scripts/check.sh`; a missing
corpus or environment fails in preflight, naming each missing item,
before any render runs.

`constraints.txt` pins every transitive dependency of the two direct
dependencies declared in `pyproject.toml`, so the plugin install in
test, audit and release environments resolves to the same tree.
`requirements-dev.txt` exact-pins the test tooling (`pytest`,
`pyright`, `build`, `twine`) and `constraints-dev.txt` pins every
transitive dependency of that tooling, compiled against
`constraints.txt` so packages shared with the plugin tree keep the
plugin-tree versions. Both constraints files govern this
repository's own environments only: end-user installs resolve from
`pyproject.toml` alone, and neither file is shipped. Regenerate
them after changing the direct dependency ranges or the tooling pins:

```sh
cd python/livekit-plugins-lingospeak
uv pip compile pyproject.toml --universal -o constraints.txt
uv pip compile requirements-dev.txt --universal --python-version 3.11 -c constraints.txt -o constraints-dev.txt
```

## Live integration script

Live integration against a real SFU is manual (it needs server-minted
credentials in the environment and deletes its own rooms afterwards):

```sh
LINGOSPEAK_AVATAR_PACKAGE=/path/to/avatar-package.lsavatar \
LINGOSPEAK_HELPER_BIN=/path/to/lingospeak-avatar-helper \
  .venv/bin/python python/livekit-plugins-lingospeak/tests/live_integration.py \
  --env-mode local --url ws://127.0.0.1:7880
```

Pass `--jsonl PATH` to also write one v2 envelope JSON line per scenario
result (run/scenario/helper/avatar digests plus the subscriber's last video
frame sequence and monotonic timestamp); `--run-id` overrides the derived
run id. Results still print as JSON on stdout.

Required for the live script: an explicit `--env-mode local|dev` (or
`LINGOSPEAK_ENV_MODE`; there is no default mode and no production mode)
and `--url`/`LIVEKIT_URL` (loopback hosts only in local mode; the
allowlisted dev SFU host in dev mode). Credentials are supplied by name
in the dev-scoped names `LSW_DEV_LIVEKIT_AGENT_API_KEY` and
`LSW_DEV_LIVEKIT_AGENT_API_SECRET` to mint the worker, agent and
subscriber tokens in-process, plus `LSW_DEV_LIVEKIT_API_KEY` and
`LSW_DEV_LIVEKIT_API_SECRET` for the room-delete API call; any
production-scoped `LSW_LIVEKIT_AGENT_API_KEY` name present in the
environment is refused as mixed credentials. Values are never printed,
and a missing mode or URL is refused before any network or credential use.

## Real-SFU two-agent test

`tests/test_real_sfu_two_agent.py` starts a local prebuilt `livekit-server`
binary on 127.0.0.1 with a per-run throwaway key pair, joins two agents plus
the avatar runner in one room, and asserts that only the bound agent's audio
drives the avatar, the avatar token is publish-only for media with the data
permission the control RPCs need, and no credential appears in participant
metadata or attributes. The engine is in-memory, so no companion renderer
program or avatar package is needed. The test skips cleanly when no server
binary is present:

```sh
livekit-server --version   # or set LIVEKIT_SERVER_BIN=/path/to/livekit-server
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/test_real_sfu_two_agent.py -v
```

Locally the server uses a free port block inside 21400-21499. Pin the
signalling port with `LIVEKIT_SERVER_PORT` (for example `7880`).
The CI workflow (`.github/workflows/ci.yml`) runs the Python
suite and the Node checks on GitHub runners, including this real-SFU
test against a downloaded server binary, and the daily workflow
additionally runs against the newest published framework releases.
Put a prebuilt server binary on `PATH` (or set
`LIVEKIT_SERVER_BIN`), install the package as above, and run the same
pytest command locally.
