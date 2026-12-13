"""Guard tests for the live_integration.py preflight (A3p).

Offline only: every case must be decided before credential use, network
I/O, or child launch, so these tests never connect anywhere. The module
under test is loaded by path (tests/ is not a package); its imports are
the plugin's normal dependencies, already present where test_unit.py
runs. Cases mirror the A3p review matrix: missing mode/target,
production variants, substring-dev tricks, userinfo/backslash/tab
parser tricks, loopback pass, cross-mode (mixed) targets, and
mixed/prod-scoped credentials.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

_spec = importlib.util.spec_from_file_location(
    "live_integration", Path(__file__).with_name("live_integration.py")
)
assert _spec is not None and _spec.loader is not None
live = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(live)

DEV_CREDS = {
    "LSW_DEV_LIVEKIT_AGENT_API_KEY": "dev-agent-key-value",
    "LSW_DEV_LIVEKIT_AGENT_API_SECRET": "dev-agent-secret-value",
    "LSW_DEV_LIVEKIT_API_KEY": "dev-api-key-value",
    "LSW_DEV_LIVEKIT_API_SECRET": "dev-api-secret-value",
}
PROD_CRED_NAMES = (
    "LSW_LIVEKIT_AGENT_API_KEY",
    "LSW_LIVEKIT_AGENT_API_SECRET",
    "LSW_LIVEKIT_API_KEY",
    "LSW_LIVEKIT_API_SECRET",
)
ALL_CRED_NAMES = tuple(DEV_CREDS) + PROD_CRED_NAMES


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ALL_CRED_NAMES + ("LINGOSPEAK_ENV_MODE", "LINGOSPEAK_AVATAR_PACKAGE", "LIVEKIT_URL"):
        monkeypatch.delenv(name, raising=False)


def _set_dev_creds(monkeypatch):
    for name, value in DEV_CREDS.items():
        monkeypatch.setenv(name, value)


def _run_main(url, env_mode):
    args = SimpleNamespace(url=url, env_mode=env_mode, package=None, solo=True)
    return asyncio.run(live.main_async(args))


# --- _is_isolated_url: refused in every mode -----------------------------

REFUSED_URLS = [
    "",  # missing
    "wss://rtc.lingospeak.ai",  # production
    "wss://rtc.lingospeak.ai:7881",
    "WSS://RTC.LINGOSPEAK.AI",  # mixed case production
    "wss://rtc.lingospeak.ai.",  # trailing-dot production
    "https://rtc.lingospeak.ai",  # non-ws scheme + production
    "wss://api.lingospeak.ai",
    "wss://lingospeak.ai",
    "wss://sfu.example.invalid",  # unapproved host
    "wss://dev.example.invalid",  # unapproved "dev" host (not allowlisted)
    "wss://api-dev.lingospeak.ai",  # exact dev label, still not the dev SFU
    "wss://devrtc.lingospeak.ai",  # substring-dev tricks (rtc-dev.lingospeak.ai is the allowlisted host)
    "wss://devil.example.invalid",
    "wss://rtc.lingospeak.dev",
    "wss://dev.rtc.lingospeak.ai",
    "wss://dev@rtc.lingospeak.ai",  # userinfo tricks
    "wss://127.0.0.1@rtc.lingospeak.ai",
    "ws://user@127.0.0.1:7880",  # userinfo even on loopback
    "wss://rtc.lingospeak.ai/dev",  # path trick (host is production)
    "ws://127.0.0.1:7880/rtc",  # non-root path
    "wss://rtc.lingospeak.ai#@dev.example.invalid",  # fragment trick
    "ws://127.0.0.1:7880?token=x",  # query never carries tokens here
    "rtc.lingospeak.ai:7880",  # no scheme
    "//rtc.lingospeak.ai",  # protocol-relative
    "wss://dev.example.invalid\\@rtc.lingospeak.ai",  # backslash tricks
    "wss://rtc.lingospeak.ai\\@dev.example.invalid",
    "wss://rtc.lingospeak.ai\t@dev.example.invalid",  # tab in userinfo
    " wss://rtc.lingospeak.ai",  # whitespace
    "wss://rtc.lingospeak.ai ",
    "ws://127.0.0.1:99999",  # port out of range
    "ws://127.0.0.1:0",
    "ws://0x7f.0.0.1:7880",  # non-canonical loopback spelling
]


@pytest.mark.parametrize("url", REFUSED_URLS)
@pytest.mark.parametrize("env_mode", [None, "local", "dev"])
def test_is_isolated_url_refuses(url, env_mode):
    assert live._is_isolated_url(url, env_mode) is False


LOOPBACK_URLS = [
    "ws://127.0.0.1:7880",
    "wss://127.0.0.1:7880",
    "ws://localhost:7880",
    "ws://LOCALHOST:7880",
    "ws://localhost.:7880",  # single trailing dot, same host
    "ws://[::1]:7880",
    "ws://127.0.0.1",  # no port
]


@pytest.mark.parametrize("url", LOOPBACK_URLS)
def test_is_isolated_url_loopback_passes_local(url):
    assert live._is_isolated_url(url, "local") is True
    assert live._is_isolated_url(url) is True
    assert live._is_isolated_url(url, "dev") is False  # mixed target in dev mode


DEV_URLS = [
    "wss://rtc-dev.lingospeak.ai",
    "wss://rtc-dev.lingospeak.ai:7881",
    "wss://RTC-Dev.Lingospeak.AI",  # host case is normalized by url parsing
]


@pytest.mark.parametrize("url", DEV_URLS)
def test_is_isolated_url_allowlisted_dev_passes_dev(url):
    assert live._is_isolated_url(url, "dev") is True
    assert live._is_isolated_url(url) is True
    assert live._is_isolated_url(url, "local") is False  # mixed target in local mode


def test_is_isolated_url_dev_requires_wss():
    assert live._is_isolated_url("ws://rtc-dev.lingospeak.ai", "dev") is False


def test_derived_https_url_rebuilds_from_validated_host():
    assert live._derived_https_url("ws://127.0.0.1:7880") == "http://127.0.0.1:7880"
    assert live._derived_https_url("wss://rtc-dev.lingospeak.ai:7881") == "https://rtc-dev.lingospeak.ai:7881"
    assert live._derived_https_url("ws://[::1]:7880") == "http://[::1]:7880"


# --- redirect pinning ------------------------------------------------------


@pytest.mark.parametrize(
    "location,env_mode,allowed",
    [
        ("", "local", True),
        ("/rooms/x", "local", True),  # relative: same host
        ("ws://127.0.0.1:7880", "local", True),
        ("wss://rtc.lingospeak.ai", "local", False),  # redirect to production
        ("wss://dev.example.invalid", "local", False),
        ("//127.0.0.1:7880", "local", False),  # protocol-relative refused
        ("wss://rtc.lingospeak.ai\\@127.0.0.1", "local", False),
        ("wss://rtc-dev.lingospeak.ai", "dev", True),
        ("ws://127.0.0.1:7880", "dev", False),  # redirect to loopback in dev mode
        ("wss://rtc.lingospeak.ai", "dev", False),
    ],
)
def test_validate_redirect_location(location, env_mode, allowed):
    assert live._validate_redirect_location(location, env_mode) is allowed


# --- credential binding ----------------------------------------------------


def test_read_bound_credentials_happy_path():
    creds, refusal = live._read_bound_credentials("local", dict(DEV_CREDS))
    assert refusal is None
    assert creds["agent_key"] == DEV_CREDS["LSW_DEV_LIVEKIT_AGENT_API_KEY"]


def test_read_bound_credentials_refuses_prod_scoped_names():
    env = dict(DEV_CREDS, LSW_LIVEKIT_API_KEY="prod-scoped-junk-value")
    creds, refusal = live._read_bound_credentials("local", env)
    assert creds is None
    assert "mixed credentials" in refusal
    assert "LSW_LIVEKIT_API_KEY" in refusal
    assert "prod-scoped-junk-value" not in refusal  # values never printed


def test_read_bound_credentials_missing_lists_dev_names_only():
    creds, refusal = live._read_bound_credentials("dev", {})
    assert creds is None
    assert "LSW_DEV_LIVEKIT_AGENT_API_KEY" in refusal


def test_read_bound_credentials_refuses_whitespace_and_key_equals_secret():
    bad = dict(DEV_CREDS, LSW_DEV_LIVEKIT_API_KEY="has space")
    assert live._read_bound_credentials("local", bad)[0] is None
    bad = dict(DEV_CREDS, LSW_DEV_LIVEKIT_API_SECRET=DEV_CREDS["LSW_DEV_LIVEKIT_API_KEY"])
    assert live._read_bound_credentials("local", bad)[0] is None


# --- main_async: fail before credentials/network/child (all rc=2) ----------


def test_main_missing_mode_fails(monkeypatch, capsys):
    _set_dev_creds(monkeypatch)
    assert _run_main("ws://127.0.0.1:7880", None) == 2
    assert "--env-mode" in capsys.readouterr().err


def test_main_missing_url_fails(monkeypatch):
    _set_dev_creds(monkeypatch)
    assert _run_main("", "local") == 2
    assert _run_main(None, "local") == 2


@pytest.mark.parametrize(
    "url,env_mode",
    [
        ("wss://rtc.lingospeak.ai", "local"),  # production
        ("wss://rtc.lingospeak.ai", "dev"),
        ("wss://RTC.LINGOSPEAK.AI", "dev"),  # mixed-case production
        ("ws://127.0.0.1:7880", "dev"),  # mixed: loopback target, dev mode
        ("wss://rtc-dev.lingospeak.ai", "local"),  # mixed: dev target, local mode
        ("wss://devrtc.lingospeak.ai", "dev"),  # substring-dev trick
        ("wss://rtc.lingospeak.ai\\@dev.example.invalid", "dev"),  # backslash trick
        ("wss://rtc.lingospeak.ai\t@dev.example.invalid", "dev"),  # tab trick
        ("wss://dev@rtc.lingospeak.ai", "local"),  # userinfo trick
    ],
)
def test_main_refuses_before_credentials(monkeypatch, capsys, url, env_mode):
    _set_dev_creds(monkeypatch)
    assert _run_main(url, env_mode) == 2
    err = capsys.readouterr().err
    assert "refusing non-isolated SFU" in err
    assert "dev-agent-key-value" not in err  # credential values never surface


def test_main_prod_scoped_creds_with_loopback_fail_closed(monkeypatch, capsys):
    for name in PROD_CRED_NAMES:  # old prod-scoped names only: junk for this script
        monkeypatch.setenv(name, f"junk-{name.lower()}")
    assert _run_main("ws://127.0.0.1:7880", "local") == 2
    err = capsys.readouterr().err
    assert "mixed credentials" in err
    assert "junk-lsw_livekit_api_key" not in err


def test_main_mixed_scopes_fail_closed(monkeypatch):
    _set_dev_creds(monkeypatch)
    monkeypatch.setenv("LSW_LIVEKIT_API_SECRET", "prod-scoped-value")
    assert _run_main("ws://127.0.0.1:7880", "local") == 2


def test_main_missing_creds_loopback_fails(monkeypatch, capsys):
    assert _run_main("ws://127.0.0.1:7880", "local") == 2
    assert "LSW_DEV_LIVEKIT_AGENT_API_KEY" in capsys.readouterr().err


def test_main_loopback_passes_gate_then_stops_at_missing_package(monkeypatch, capsys):
    # URL gate + credential binding pass, then the run stops at the
    # missing avatar package — still before any network or child launch.
    _set_dev_creds(monkeypatch)
    assert _run_main("ws://127.0.0.1:7880", "local") == 2
    assert "LINGOSPEAK_AVATAR_PACKAGE" in capsys.readouterr().err


def test_main_env_mode_from_environment(monkeypatch):
    _set_dev_creds(monkeypatch)
    monkeypatch.setenv("LINGOSPEAK_ENV_MODE", "local")
    assert _run_main("ws://127.0.0.1:7880", None) == 2  # stops at missing package, gate passed
    monkeypatch.setenv("LINGOSPEAK_ENV_MODE", "bogus")
    assert _run_main("ws://127.0.0.1:7880", None) == 2  # unselectable mode refused
