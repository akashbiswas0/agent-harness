"""Dashboard credential store + generator — offline unit tests.

Monkeypatch `credentials.store_path` to a tmp file so nothing touches the real
`data/credentials.json`, and clear the managed env names so host env can't bleed in.
"""

import json
import os
import re
import stat

import pytest

from harness.api import credentials

VALID_KEY = "0x" + "ab" * 32


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    store = tmp_path / "data" / "credentials.json"
    monkeypatch.setattr(credentials, "store_path", lambda: store)
    for name in credentials.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return store


def test_save_round_trip(isolate, monkeypatch):
    credentials.save_credentials(testnet_api_key="tk", testnet_wallet_key=VALID_KEY)
    on_disk = credentials.read_store()
    assert on_disk["TESTNET_API_KEY"] == "tk"
    assert on_disk["TESTNET_WALLET_PRIVATE_KEY"] == VALID_KEY
    # A fresh load with override repopulates os.environ from disk.
    for name in credentials.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    credentials.load_into_environ()
    assert os.environ["TESTNET_API_KEY"] == "tk"


def test_store_file_is_0600(isolate):
    credentials.save_credentials(testnet_api_key="tk")
    mode = stat.S_IMODE(isolate.stat().st_mode)
    assert oct(mode) == oct(0o600)


def test_save_sets_os_environ_and_flips_configured(isolate):
    from harness.delphi.preflight import is_configured

    assert is_configured("testnet") is False
    credentials.save_credentials(testnet_api_key="tk", testnet_wallet_key=VALID_KEY)
    assert is_configured("testnet") is True


def test_validate_wallet_key_accepts_and_rejects():
    # 64 hex with OR without the 0x prefix are both accepted (MetaMask exports without it).
    credentials.validate_wallet_key(VALID_KEY)          # 0x + 64 hex
    credentials.validate_wallet_key("ab" * 32)          # 64 hex, no prefix
    credentials.validate_wallet_key("AB" * 32)          # case-insensitive
    for bad in ("0x123", "0x" + "zz" * 32, "0x" + "ab" * 31, "ab" * 31, VALID_KEY + "ab"):
        with pytest.raises(ValueError):
            credentials.validate_wallet_key(bad)


def test_save_accepts_wallet_key_without_0x_prefix(isolate):
    from harness.delphi.preflight import is_configured

    credentials.save_credentials(testnet_api_key="tk", testnet_wallet_key="ab" * 32)
    assert is_configured("testnet") is True
    # Stored exactly as given (no silent 0x rewrite).
    assert credentials.read_store()["TESTNET_WALLET_PRIVATE_KEY"] == "ab" * 32


def test_save_rejects_bad_wallet_key_and_does_not_persist(isolate):
    with pytest.raises(ValueError):
        credentials.save_credentials(testnet_wallet_key="0xnothex")
    assert not isolate.exists()  # nothing written when validation fails


def test_generate_testnet_wallet_format_unique_and_no_persist(isolate):
    a = credentials.generate_testnet_wallet()
    b = credentials.generate_testnet_wallet()
    assert re.fullmatch(r"0x[0-9a-fA-F]{64}", a)
    assert a != b
    assert not isolate.exists()  # generating never writes the store


def test_a_key_saved_in_the_dashboard_survives_a_restart_with_another_key_in_env(isolate, monkeypatch):
    # The setup screen came back at every start: `.env` held a rejected key, and it replaced
    # the working key the user had saved in the dashboard.
    credentials.save_credentials(testnet_api_key="saved-in-dashboard")
    monkeypatch.setenv("TESTNET_API_KEY", "old-key-in-env-file")  # what `--env-file .env` sets
    monkeypatch.setenv("MAINNET_API_KEY", "only-in-env-file")
    credentials.load_into_environ()
    assert os.environ["TESTNET_API_KEY"] == "saved-in-dashboard"
    # A name nobody saved in the dashboard still comes from the environment.
    assert os.environ["MAINNET_API_KEY"] == "only-in-env-file"


def test_load_tolerates_missing_and_corrupt_file(isolate):
    # Missing file -> no raise, nothing set.
    credentials.load_into_environ()
    assert "TESTNET_API_KEY" not in os.environ
    # Corrupt JSON -> no raise (fail open to unconfigured).
    isolate.parent.mkdir(parents=True, exist_ok=True)
    isolate.write_text("{not json")
    credentials.load_into_environ()
    assert credentials.read_store() == {}


def test_allow_mainnet_tristate(isolate):
    credentials.save_credentials(allow_mainnet=True)
    assert os.environ["ALLOW_MAINNET"] == "1"
    credentials.save_credentials(allow_mainnet=None)  # unchanged
    assert os.environ["ALLOW_MAINNET"] == "1"
    credentials.save_credentials(allow_mainnet=False)
    assert os.environ["ALLOW_MAINNET"] == "0"


def test_configured_status_booleans_only(isolate):
    credentials.save_credentials(openrouter_api_key="or-key")
    status = credentials.configured_status()
    assert status["openrouter_configured"] is True
    assert all(isinstance(v, bool) for v in status.values())
    # No secret value leaks into the status.
    assert "or-key" not in json.dumps(status)
