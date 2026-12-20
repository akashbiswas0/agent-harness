"""sidecar.start() credential routing — the security-critical mainnet path, offline.

Mocks subprocess.Popen (no node spawned) and captures the child env to prove which
wallet key / API key / network / flags are injected. This is the boundary-contract code
(secrets routed by name into the child env), so a regression here must fail a test.

The harness reads the user-facing TESTNET_*/MAINNET_* names and injects the SDK's fixed
names (WALLET_PRIVATE_KEY / DELPHI_API_ACCESS_KEY) into the child — so the tests SET the
TESTNET_*/MAINNET_* names and ASSERT on the injected SDK names.
"""

import shutil
import subprocess

import pytest

from harness.api import sidecar

_REAL_POPEN = subprocess.Popen  # the fixture replaces subprocess.Popen

DOWN = "http://127.0.0.1:59998"  # nothing listening -> is_healthy is False
TESTNET_KEY = "0x" + "11" * 32
MAINNET_KEY = "0x" + "22" * 32


class _FakeProc:
    pid = 4242


@pytest.fixture
def capture(monkeypatch, tmp_path):
    """Patch start()'s side effects so it builds + 'spawns' but touches nothing real."""
    cap: dict = {}

    def fake_popen(argv, **kw):
        cap["argv"] = argv
        cap["env"] = kw.get("env")
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(sidecar.daemon, "write_pid", lambda *a, **k: None)
    monkeypatch.setattr(sidecar, "is_healthy", lambda url: False)
    monkeypatch.setattr(sidecar.daemon, "status", lambda pf: (False, None))
    # Clean slate: the source names we set, plus the SDK names so host env can't bleed in.
    for v in (
        "TESTNET_WALLET_PRIVATE_KEY", "MAINNET_WALLET_PRIVATE_KEY",
        "TESTNET_API_KEY", "MAINNET_API_KEY",
        "WALLET_PRIVATE_KEY", "DELPHI_API_ACCESS_KEY",
        "ALLOW_MAINNET", "ALLOW_TRADES",
    ):
        monkeypatch.delenv(v, raising=False)
    cap["_db"] = str(tmp_path / "batch.db")
    return cap


def test_testnet_uses_testnet_creds(capture, monkeypatch):
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", TESTNET_KEY)
    monkeypatch.setenv("TESTNET_API_KEY", "tkey")
    sidecar.start(capture["_db"], DOWN, allow_trades=True, network="testnet")
    env = capture["env"]
    assert env["DELPHI_NETWORK"] == "testnet"
    assert env["WALLET_PRIVATE_KEY"] == TESTNET_KEY
    assert env["DELPHI_API_ACCESS_KEY"] == "tkey"
    assert env["ALLOW_TRADES"] == "1"
    assert env["ALLOW_MAINNET"] == "0"


def test_mainnet_requires_its_own_creds(capture, monkeypatch):
    # Only the testnet key is present — mainnet must fail closed, not fall back.
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", TESTNET_KEY)
    with pytest.raises(RuntimeError, match="mainnet selected but not configured"):
        sidecar.start(capture["_db"], DOWN, allow_trades=True, network="mainnet")
    assert "argv" not in capture  # never reached Popen


def test_mainnet_uses_mainnet_key_never_the_testnet_key(capture, monkeypatch):
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", TESTNET_KEY)  # must NOT be used on mainnet
    monkeypatch.setenv("MAINNET_WALLET_PRIVATE_KEY", MAINNET_KEY)
    monkeypatch.setenv("MAINNET_API_KEY", "mkey")
    monkeypatch.setenv("ALLOW_MAINNET", "1")
    sidecar.start(capture["_db"], DOWN, allow_trades=True, network="mainnet")
    env = capture["env"]
    assert env["DELPHI_NETWORK"] == "mainnet"
    assert env["WALLET_PRIVATE_KEY"] == MAINNET_KEY      # the mainnet key, not the testnet one
    assert env["DELPHI_API_ACCESS_KEY"] == "mkey"
    assert env["ALLOW_MAINNET"] == "1"


def test_mainnet_switches_allow_mainnet_off_when_operator_did_not_set_it(capture, monkeypatch):
    monkeypatch.setenv("MAINNET_WALLET_PRIVATE_KEY", MAINNET_KEY)
    monkeypatch.setenv("MAINNET_API_KEY", "mkey")
    # ALLOW_MAINNET intentionally unset by the fixture
    sidecar.start(capture["_db"], DOWN, allow_trades=True, network="mainnet")
    assert capture["env"]["ALLOW_MAINNET"] == "0"


def test_env_file_cannot_switch_mainnet_on_behind_the_harness(capture, monkeypatch, tmp_path):
    """The child loads `.env` with --env-file, which fills names missing from its env. With
    mainnet off in the harness, `.env`'s ALLOW_MAINNET=1 must not reach the sidecar."""
    if shutil.which("node") is None:
        pytest.skip("node is not installed, so --env-file cannot be run")
    svc = tmp_path / "services" / "delphi-svc"
    (svc / "src").mkdir(parents=True)
    (svc / "src" / "server.ts").write_text("")
    (svc / "node_modules").mkdir()
    env_file = tmp_path / ".env"
    env_file.write_text("ALLOW_MAINNET=1\n")
    monkeypatch.setattr(sidecar, "repo_root", lambda: tmp_path)
    monkeypatch.setenv("MAINNET_WALLET_PRIVATE_KEY", MAINNET_KEY)
    monkeypatch.setenv("MAINNET_API_KEY", "mkey")
    sidecar.start(capture["_db"], DOWN, allow_trades=True, network="mainnet")
    assert f"--env-file={env_file}" in capture["argv"]
    probe = _REAL_POPEN(
        ["node", f"--env-file={env_file}", "-e", "process.stdout.write(process.env.ALLOW_MAINNET ?? 'unset')"],
        env=capture["env"], stdout=subprocess.PIPE, text=True,
    )
    seen, _ = probe.communicate(timeout=30)
    assert seen == "0"


def test_read_only_start_switches_allow_trades_off(capture, monkeypatch):
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", TESTNET_KEY)
    monkeypatch.setenv("TESTNET_API_KEY", "tkey")
    monkeypatch.setenv("ALLOW_TRADES", "1")
    sidecar.start(capture["_db"], DOWN, allow_trades=False, network="testnet")
    assert capture["env"]["ALLOW_TRADES"] == "0"


def test_env_file_cannot_switch_trades_on_behind_the_harness(capture, monkeypatch, tmp_path):
    """With trades off, .env's ALLOW_TRADES=1 must not reach the sidecar."""
    if shutil.which("node") is None:
        pytest.skip("node is not installed, so --env-file cannot be run")
    svc = tmp_path / "services" / "delphi-svc"
    (svc / "src").mkdir(parents=True)
    (svc / "src" / "server.ts").write_text("")
    (svc / "node_modules").mkdir()
    env_file = tmp_path / ".env"
    env_file.write_text("ALLOW_TRADES=1\n")
    monkeypatch.setattr(sidecar, "repo_root", lambda: tmp_path)
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", TESTNET_KEY)
    monkeypatch.setenv("TESTNET_API_KEY", "tkey")
    sidecar.start(capture["_db"], DOWN, allow_trades=False, network="testnet")
    probe = _REAL_POPEN(
        ["node", f"--env-file={env_file}", "-e", "process.stdout.write(process.env.ALLOW_TRADES ?? 'unset')"],
        env=capture["env"], stdout=subprocess.PIPE, text=True,
    )
    seen, _ = probe.communicate(timeout=30)
    assert seen == "0"


def test_unknown_network_rejected(capture, monkeypatch):
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", TESTNET_KEY)
    with pytest.raises(RuntimeError, match="unknown network"):
        sidecar.start(capture["_db"], DOWN, allow_trades=True, network="devnet")
