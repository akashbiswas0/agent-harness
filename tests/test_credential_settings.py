import json
import stat

import pytest
from fastapi.testclient import TestClient

from harness.api import credentials
from harness.api.app import create_app

"""
#45: the Credentials page's backend. Secrets never leave the server in full, an empty field never
wipes a saved value, and saves land in the existing 0600 data/credentials.json store.
"""

SECRET = "sk-ant-secret-0123456789wxyz"
WALLET = "0x" + "ab" * 32


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    store = tmp_path / "data" / "credentials.json"
    monkeypatch.setattr(credentials, "store_path", lambda: store)
    monkeypatch.setattr(credentials, "_EXTERNAL", set())
    for name in credentials.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return store


def _client(tmp_path, auth_token=None):
    return TestClient(create_app(
        db_path=str(tmp_path / "batch.db"), configs_dir=str(tmp_path / "ui"),
        sidecar_base_url="http://127.0.0.1:59997", auth_token=auth_token, dist_dir=None,
    ))


def _row(rows, name):
    return next(r for r in rows if r["name"] == name)


def test_secrets_are_masked_to_last_four(isolate):
    credentials.save_settings({"OPENROUTER_API_KEY": SECRET, "TESTNET_WALLET_PRIVATE_KEY": WALLET,
                               "TESTNET_WALLET_ADDRESS": "0x" + "12" * 20})
    rows = credentials.list_settings()
    assert _row(rows, "OPENROUTER_API_KEY")["value"] == "••••wxyz"
    assert _row(rows, "TESTNET_WALLET_PRIVATE_KEY")["value"] == "••••abab"
    assert _row(rows, "TESTNET_WALLET_ADDRESS")["value"] == "0x" + "12" * 20  # not a secret
    assert _row(rows, "MAINNET_API_KEY")["set"] is False and _row(rows, "MAINNET_API_KEY")["value"] is None
    assert SECRET not in json.dumps(rows) and WALLET not in json.dumps(rows)


def test_short_secret_shows_no_characters():
    assert credentials.mask("abcd1234") == "••••"


def test_empty_field_does_not_wipe(isolate):
    credentials.save_settings({"OPENROUTER_API_KEY": SECRET})
    credentials.save_settings({"OPENROUTER_API_KEY": "", "TESTNET_API_KEY": None, "OPENROUTER_MODEL": "  "})
    assert credentials.read_store()["OPENROUTER_API_KEY"] == SECRET
    assert oct(stat.S_IMODE(isolate.stat().st_mode)) == oct(0o600)


def test_bad_field_rejects_whole_save(isolate):
    with pytest.raises(ValueError) as e:
        credentials.save_settings({"OPENROUTER_API_KEY": SECRET, "TESTNET_WALLET_ADDRESS": "nope"})
    assert "nope" not in str(e.value)
    assert credentials.read_store() == {}
    with pytest.raises(ValueError):
        credentials.save_settings({"PATH": "/evil"})


def test_env_override_flagged(isolate, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    credentials.load_into_environ()
    assert _row(credentials.list_settings(), "OPENROUTER_API_KEY")["env_override"] is True


def test_a_saved_value_is_no_longer_marked_as_from_env(isolate, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    credentials.load_into_environ()
    credentials.save_settings({"OPENROUTER_API_KEY": "sk-or-" + "b" * 30})
    assert _row(credentials.list_settings(), "OPENROUTER_API_KEY")["env_override"] is False
    # And at the next start the saved one is used, so it is still not "from .env".
    monkeypatch.setenv("OPENROUTER_API_KEY", SECRET)
    credentials.load_into_environ()
    assert _row(credentials.list_settings(), "OPENROUTER_API_KEY")["env_override"] is False


def test_api_round_trip_never_echoes_secret(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/credentials/settings", json={"values": {"OPENROUTER_API_KEY": SECRET}})
    assert r.status_code == 200 and SECRET not in r.text
    r = c.post("/api/credentials/settings", json={"values": {"OPENROUTER_API_KEY": ""}})
    assert _row(r.json(), "OPENROUTER_API_KEY")["set"] is True
    r = c.get("/api/credentials/settings")
    assert SECRET not in r.text and _row(r.json(), "OPENROUTER_API_KEY")["value"] == "••••wxyz"
    assert c.get("/api/credentials/status").json()["openrouter_configured"] is True


def test_api_validation_error_is_422_without_value(tmp_path):
    r = _client(tmp_path).post("/api/credentials/settings",
                               json={"values": {"MAINNET_WALLET_PRIVATE_KEY": "0xdeadbeef"}})
    assert r.status_code == 422 and "deadbeef" not in r.text


def test_api_requires_token_when_configured(tmp_path):
    c = _client(tmp_path, auth_token="t")
    assert c.get("/api/credentials/settings").status_code == 401
    assert c.post("/api/credentials/settings", json={"values": {}}).status_code == 401
    assert c.get("/api/credentials/settings", headers={"X-Dashboard-Token": "t"}).status_code == 200
