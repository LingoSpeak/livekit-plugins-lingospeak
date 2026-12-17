# Development (repository only, not shipped)

Contributor setup, live-test instructions and test-tooling pins for this
repository. This file is not included in the wheel or sdist; the shipped
`README.md` is the customer-facing install and usage guide.

## Setup

From the repository root:

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python pytest==9.2.0 pyright build==1.6.1 twine==7.0.0
uv pip install --python .venv/bin/python -c python/livekit-plugins-lingospeak/constraints.txt -e python/livekit-plugins-lingospeak
.venv/bin/pyright --pythonpath .venv/bin/python -p python/livekit-plugins-lingospeak
.venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/test_unit.py
```

`constraints.txt` pins every transitive dependency of the two direct
dependencies declared in `pyproject.toml`, so the plugin install in
test, audit and release environments resolves to the same tree. The
tooling above is exact-pinned but installed without the constraints
file, so tooling-only transitive dependencies can still float.
Regenerate it after changing the direct pins:

```sh
cd python/livekit-plugins-lingospeak
uv pip compile pyproject.toml --universal -o constraints.txt
```

## Live integration script

Live integration against a real SFU is manual (it needs server-minted
credentials in the environment and deletes its own rooms afterwards):

```sh
LINGOSPEAK_AVATAR_PACKAGE=/path/to/avatar-package.lsavatar \
LINGOSPEAK_HELPER_BIN=/path/to/lingospeak-avatar-helper \
  .venv/bin/python python/livekit-plugins-lingospeak/tests/live_integration.py
```

Pass `--jsonl PATH` to also write one v2 envelope JSON line per scenario
result (run/scenario/helper/avatar digests plus the subscriber's last video
frame sequence and monotonic timestamp); `--run-id` overrides the derived
run id. Results still print as JSON on stdout.

Required environment for the live script: `LIVEKIT_URL` (or pass `--url`),
`LSW_LIVEKIT_AGENT_API_KEY` and `LSW_LIVEKIT_AGENT_API_SECRET` to mint the worker,
agent and subscriber tokens in-process, plus `LSW_LIVEKIT_API_KEY` and
`LSW_LIVEKIT_API_SECRET` for the room-delete API call. Values are never printed.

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
signalling port with `LIVEKIT_SERVER_PORT` (for example `7880` in CI). To
run the test in CI, put a prebuilt server binary on `PATH` (or set
`LIVEKIT_SERVER_BIN`), install the package as above, and run the same
pytest command. A GitHub Actions step for a Linux runner:

```yaml
- name: Install the LiveKit server binary
  run: |
    curl -fsSLO https://github.com/livekit/livekit/releases/download/v1.14.0/livekit_1.14.0_linux_amd64.tar.gz
    tar -xzf livekit_1.14.0_linux_amd64.tar.gz livekit-server
    sudo install -m 0755 livekit-server /usr/local/bin/livekit-server
- name: Real-SFU two-agent test
  env:
    LIVEKIT_SERVER_PORT: "7880"
  run: .venv/bin/python -m pytest python/livekit-plugins-lingospeak/tests/test_real_sfu_two_agent.py -v
```
