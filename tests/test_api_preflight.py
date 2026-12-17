import pytest
from fastapi.testclient import TestClient

from harness.api.app import create_app
from harness.delphi import preflight
from harness.delphi.preflight import (
    PreflightOutcome,
    check_credentials,
    is_configured,
    resolve_active_network,
)

DOWN_SIDECAR = "http://127.0.0.1:59999"  # nothing listening -> network falls back to env default


def _clear_creds(monkeypatch):
    for name in (
        "DELPHI_NETWORK",
        "TESTNET_API_KEY",
        "MAINNET_API_KEY",
        "TESTNET_WALLET_PRIVATE_KEY",
        "MAINNET_WALLET_PRIVATE_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


# is_configured: both keys required
def test_is_configured_requires_both_keys(monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("TESTNET_API_KEY", "tk")
    assert is_configured("testnet") is False  # wallet key still missing
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", "0x" + "ab" * 32)
    assert is_configured("testnet") is True


# resolve_active_network: the gate's network-selection logic
def test_resolve_prefers_sidecar_network(monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("DELPHI_NETWORK", "testnet")  # ignored when the sidecar is up
    assert resolve_active_network("mainnet") == "mainnet"


def test_resolve_honours_explicit_env_when_sidecar_down(monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("DELPHI_NETWORK", "mainnet")
    assert resolve_active_network(None) == "mainnet"


def test_resolve_falls_back_to_configured_network(monkeypatch):
    # mainnet-only creds, no explicit DELPHI_NETWORK -> don't default to (unconfigured) testnet.
    _clear_creds(monkeypatch)
    monkeypatch.setenv("MAINNET_API_KEY", "mk")
    monkeypatch.setenv("MAINNET_WALLET_PRIVATE_KEY", "0x" + "cd" * 32)
    assert resolve_active_network(None) == "mainnet"


def test_resolve_defaults_to_testnet_when_nothing_configured(monkeypatch):
    _clear_creds(monkeypatch)
    assert resolve_active_network(None) == "testnet"


# verdict logic (no network)
def test_check_not_configured_when_key_missing(monkeypatch):
    monkeypatch.delenv("TESTNET_API_KEY", raising=False)
    # probe must NOT be called when there's no key to check
    def boom(*_a, **_k):
        raise AssertionError("probe should not run without a key")

    out = check_credentials("testnet", probe=boom)
    assert out.status == "not_configured"


def test_check_uses_mainnet_key_and_probe(monkeypatch):
    monkeypatch.setenv("MAINNET_API_KEY", "mk")
    monkeypatch.setenv("TESTNET_API_KEY", "testnet-key")  # must be ignored for mainnet
    seen = {}

    def fake(base, key):
        seen["base"], seen["key"] = base, key
        return PreflightOutcome("ok", "fine")

    out = check_credentials("mainnet", probe=fake)
    assert out.status == "ok"
    assert seen["key"] == "mk"  # mainnet uses only MAINNET_API_KEY, never the testnet key
    assert "api.delphi.fyi" in seen["base"]


def test_mainnet_never_falls_back_to_testnet_key(monkeypatch):
    monkeypatch.delenv("MAINNET_API_KEY", raising=False)
    monkeypatch.setenv("TESTNET_API_KEY", "testnet-key")
    out = check_credentials("mainnet", probe=lambda b, k: PreflightOutcome("ok", ""))
    assert out.status == "not_configured"


# endpoint (monkeypatched)
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DELPHI_NETWORK", "testnet")
    app = create_app(
        db_path=str(tmp_path / "batch.db"),
        configs_dir=str(tmp_path / "ui"),
        sidecar_base_url=DOWN_SIDECAR,
        dist_dir=None,
    )
    return TestClient(app)


def _patch_check(monkeypatch, outcome: PreflightOutcome):
    # The endpoint imported check_credentials into the live router's namespace.
    monkeypatch.setattr("harness.api.routers.live.check_credentials", lambda net: outcome)


def test_preflight_ok(client, monkeypatch):
    _patch_check(monkeypatch, PreflightOutcome("ok", "accepted"))
    r = client.get("/api/preflight")
    assert r.status_code == 200
    body = r.json()
    assert body == {"ok": True, "network": "testnet", "status": "ok", "detail": "accepted"}


def test_preflight_invalid(client, monkeypatch):
    _patch_check(monkeypatch, PreflightOutcome("invalid", "rejected (403)"))
    body = client.get("/api/preflight").json()
    assert body["ok"] is False and body["status"] == "invalid"


def test_preflight_not_configured(client, monkeypatch):
    _patch_check(monkeypatch, PreflightOutcome("not_configured", "no key"))
    body = client.get("/api/preflight").json()
    assert body["ok"] is False and body["status"] == "not_configured"


def test_preflight_unreachable_is_not_ok_but_distinct(client, monkeypatch):
    # backend reports ok=False for unreachable; the FRONTEND fails open on it.
    _patch_check(monkeypatch, PreflightOutcome("unreachable", "timeout"))
    body = client.get("/api/preflight").json()
    assert body["ok"] is False and body["status"] == "unreachable"


def test_preflight_opens_when_the_other_network_works(client, monkeypatch):
    # A rejected testnet key locked the whole dashboard for a person who only uses mainnet.
    verdicts = {
        "testnet": PreflightOutcome("invalid", "the Delphi API rejected the key (401)"),
        "mainnet": PreflightOutcome("ok", "accepted"),
    }
    monkeypatch.setattr("harness.api.routers.live.check_credentials", lambda net: verdicts[net])
    monkeypatch.setenv("DELPHI_NETWORK", "testnet")
    body = client.get("/api/preflight").json()
    assert body["ok"] is True and body["status"] == "ok" and body["network"] == "mainnet"
    assert "401" in body["detail"]  # the rejected key is still reported


def test_preflight_stays_shut_when_no_network_works(client, monkeypatch):
    verdicts = {
        "testnet": PreflightOutcome("invalid", "rejected (401)"),
        "mainnet": PreflightOutcome("not_configured", "no key"),
    }
    monkeypatch.setattr("harness.api.routers.live.check_credentials", lambda net: verdicts[net])
    monkeypatch.setenv("DELPHI_NETWORK", "testnet")
    body = client.get("/api/preflight").json()
    assert body["ok"] is False and body["status"] == "invalid" and body["network"] == "testnet"


def test_preflight_falls_back_to_env_network_when_sidecar_down(client, monkeypatch):
    # sidecar is down (DOWN_SIDECAR) -> network resolves from DELPHI_NETWORK env.
    seen = {}

    def fake(net):
        seen["net"] = net
        return PreflightOutcome("ok", "")

    monkeypatch.setattr("harness.api.routers.live.check_credentials", fake)
    monkeypatch.setenv("DELPHI_NETWORK", "mainnet")
    body = client.get("/api/preflight").json()
    assert seen["net"] == "mainnet"
    assert body["network"] == "mainnet"


# SDK version check (#112)
def test_sdk_status_warns_when_installed_is_behind_npm():
    from harness.delphi.preflight import sdk_status

    s = sdk_status(installed=lambda: "2.1.0", latest=lambda: "2.6.2", use_cache=False)
    assert s.behind and "2.1.0 is behind npm latest 2.6.2" in s.detail
    s = sdk_status(installed=lambda: "2.10.0", latest=lambda: "2.9.3", use_cache=False)
    assert not s.behind  # compared as numbers, not text
    s = sdk_status(installed=lambda: "2.6.2", latest=lambda: "2.6.2", use_cache=False)
    assert not s.behind and "latest" in s.detail


def test_sdk_status_never_fails_on_missing_install_or_unreachable_npm():
    from harness.delphi.preflight import sdk_status

    s = sdk_status(installed=lambda: None, latest=lambda: "2.6.2", use_cache=False)
    assert not s.behind and "not installed" in s.detail
    s = sdk_status(installed=lambda: "2.6.2", latest=lambda: None, use_cache=False)
    assert not s.behind and "could not reach npm" in s.detail
