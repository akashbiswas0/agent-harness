import os

import pytest
from fastapi.testclient import TestClient

from harness.api import credentials
from harness.api.app import create_app
from harness.delphi.preflight import is_configured

"""
The real-money settings (ALLOW_MAINNET and the two wallet keys) when `.env` / the shell and the
dashboard store disagree. Every other setting lets the dashboard win; these fall back to the safe
value instead: mainnet off, and no wallet key for that network.
"""

KEY_A = "0x" + "ab" * 32
KEY_B = "0x" + "cd" * 32


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    store = tmp_path / "data" / "credentials.json"
    monkeypatch.setattr(credentials, "store_path", lambda: store)
    monkeypatch.setattr(credentials, "_EXTERNAL", set())
    for name in credentials.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return store


def _restart(monkeypatch, **env):
    """A fresh start: the store stays, os.environ is what `.env` and the shell give."""
    for name in credentials.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    credentials.load_into_environ()


def _row(name):
    return next(r for r in credentials.list_settings() if r["name"] == name)


def test_an_allow_saved_in_the_dashboard_does_not_beat_off_in_env(monkeypatch):
    credentials.save_credentials(allow_mainnet=True)
    _restart(monkeypatch, ALLOW_MAINNET="0")
    assert os.environ["ALLOW_MAINNET"] == "0"
    assert credentials.configured_status()["mainnet_allowed"] is False
    assert _row("ALLOW_MAINNET")["conflict"] is True


def test_off_saved_in_the_dashboard_does_not_lose_to_allow_in_env(monkeypatch):
    credentials.save_credentials(allow_mainnet=False)
    _restart(monkeypatch, ALLOW_MAINNET="1")
    assert os.environ["ALLOW_MAINNET"] == "0"
    assert _row("ALLOW_MAINNET")["conflict"] is True


def test_allow_from_one_source_alone_still_works(monkeypatch):
    credentials.save_credentials(allow_mainnet=True)
    _restart(monkeypatch)
    assert os.environ["ALLOW_MAINNET"] == "1"
    assert _row("ALLOW_MAINNET")["conflict"] is False

    credentials.write_store({"ALLOW_MAINNET": ""})
    _restart(monkeypatch, ALLOW_MAINNET="1")
    assert os.environ["ALLOW_MAINNET"] == "1"
    assert _row("ALLOW_MAINNET")["conflict"] is False


def test_the_dashboard_cannot_switch_mainnet_on_while_env_says_off(monkeypatch):
    _restart(monkeypatch, ALLOW_MAINNET="0")
    with pytest.raises(ValueError, match="switched off in .env"):
        credentials.save_credentials(allow_mainnet=True)
    assert os.environ["ALLOW_MAINNET"] == "0"
    assert "ALLOW_MAINNET" not in credentials.read_store()


def test_the_dashboard_can_always_switch_mainnet_off(monkeypatch):
    _restart(monkeypatch, ALLOW_MAINNET="1")
    credentials.save_credentials(allow_mainnet=False)
    assert os.environ["ALLOW_MAINNET"] == "0"
    assert _row("ALLOW_MAINNET")["conflict"] is True
    _restart(monkeypatch, ALLOW_MAINNET="1")
    assert os.environ["ALLOW_MAINNET"] == "0"


def test_two_different_wallet_keys_means_no_key(monkeypatch):
    credentials.save_settings({"MAINNET_WALLET_PRIVATE_KEY": KEY_A, "MAINNET_API_KEY": "mk"})
    _restart(monkeypatch, MAINNET_WALLET_PRIVATE_KEY=KEY_B)
    assert "MAINNET_WALLET_PRIVATE_KEY" not in os.environ
    assert is_configured("mainnet") is False
    row = _row("MAINNET_WALLET_PRIVATE_KEY")
    assert row["conflict"] is True and row["set"] is False


def test_the_same_wallet_key_written_differently_is_not_a_conflict(monkeypatch):
    credentials.save_settings({"TESTNET_WALLET_PRIVATE_KEY": KEY_A})
    _restart(monkeypatch, TESTNET_WALLET_PRIVATE_KEY=KEY_A[2:].upper())
    assert os.environ["TESTNET_WALLET_PRIVATE_KEY"] == KEY_A
    assert _row("TESTNET_WALLET_PRIVATE_KEY")["conflict"] is False


def test_the_dashboard_cannot_save_a_wallet_key_that_differs_from_env(monkeypatch):
    _restart(monkeypatch, MAINNET_WALLET_PRIVATE_KEY=KEY_B)
    with pytest.raises(ValueError, match="different key is set in .env") as e:
        credentials.save_settings({"MAINNET_WALLET_PRIVATE_KEY": KEY_A})
    assert KEY_A[4:] not in str(e.value) and KEY_B[4:] not in str(e.value)
    assert os.environ["MAINNET_WALLET_PRIVATE_KEY"] == KEY_B
    assert credentials.read_store() == {}


def test_saving_the_env_key_again_clears_the_conflict(monkeypatch):
    credentials.save_settings({"MAINNET_WALLET_PRIVATE_KEY": KEY_A})
    _restart(monkeypatch, MAINNET_WALLET_PRIVATE_KEY=KEY_B)
    credentials.save_settings({"MAINNET_WALLET_PRIVATE_KEY": KEY_B})
    assert os.environ["MAINNET_WALLET_PRIVATE_KEY"] == KEY_B
    assert _row("MAINNET_WALLET_PRIVATE_KEY")["conflict"] is False
    _restart(monkeypatch, MAINNET_WALLET_PRIVATE_KEY=KEY_B)
    assert os.environ["MAINNET_WALLET_PRIVATE_KEY"] == KEY_B


def test_the_api_refuses_with_422_and_lists_the_conflict(tmp_path, monkeypatch):
    credentials.save_credentials(allow_mainnet=True)
    monkeypatch.setenv("ALLOW_MAINNET", "0")
    c = TestClient(create_app(
        db_path=str(tmp_path / "batch.db"), configs_dir=str(tmp_path / "ui"),
        sidecar_base_url="http://127.0.0.1:59997", auth_token=None, dist_dir=None,
    ))
    rows = c.get("/api/credentials/settings").json()
    assert next(r for r in rows if r["name"] == "ALLOW_MAINNET")["conflict"] is True
    r = c.post("/api/credentials/settings", json={"values": {"ALLOW_MAINNET": "1"}})
    assert r.status_code == 422
    assert c.get("/api/credentials/status").json()["mainnet_allowed"] is False
