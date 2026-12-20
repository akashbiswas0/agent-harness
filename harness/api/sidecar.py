import os
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from harness import daemon
from harness.delphi.client import DelphiError, HttpDelphiClient
from harness.delphi.preflight import is_configured

"""
Start/stop the TS sidecar (`services/delphi-svc`) from the dashboard,
so a trader can bring it up without a second terminal.
"""


def repo_root() -> Path:
    # harness/api/sidecar.py -> parents[2] is the repo root.
    return Path(__file__).resolve().parents[2]


def svc_dir() -> Path:
    return repo_root() / "services" / "delphi-svc"


def _paths(db_path: str) -> tuple[Path, Path]:
    data_dir = Path(db_path).parent
    return data_dir / "sidecar.pid", data_dir / "sidecar.log"


def _port(base_url: str) -> str | None:
    try:
        return str(urlparse(base_url).port) if urlparse(base_url).port else None
    except ValueError:
        return None


def is_healthy(base_url: str) -> bool:
    client = HttpDelphiClient(base_url=base_url)
    try:
        client.health()
        return True
    except DelphiError:
        return False
    finally:
        client.close()


def status(db_path: str, base_url: str) -> dict:
    pid_file, _ = _paths(db_path)
    running, pid = daemon.status(pid_file)
    return {
        "running": running,
        "healthy": is_healthy(base_url),
        "pid": pid,
        "base_url": base_url,
    }


def networks_info(base_url: str) -> dict:
    """Which networks have credentials configured (booleans only — never the secrets),
    whether mainnet trading is permitted, and which chain the sidecar is on right now.

    "configured" = BOTH the API access key and the wallet private key exist for that network
    (via preflight.is_configured) — the same notion the launch gate uses, so the selector and
    the gate can't disagree. The dashboard uses these to enable/disable the network choices
    without ever seeing key material.
    """
    current = None
    client = HttpDelphiClient(base_url=base_url)
    try:
        current = client.health().network
    except DelphiError:
        current = None
    finally:
        client.close()
    return {
        "testnet_configured": is_configured("testnet"),
        "mainnet_configured": is_configured("mainnet"),
        "mainnet_allowed": os.environ.get("ALLOW_MAINNET") == "1",
        "current_network": current,
    }


def _resolve_creds(net: str) -> tuple[str, str]:
    """(wallet_key, api_key) for `net`, read by name from the harness env.

    Fail-CLOSED for mainnet: it requires its OWN MAINNET_* creds and never falls back to the
    TESTNET_* names — signing a real-money trade with the testnet key must be impossible.
    """
    if net == "mainnet":
        pk = os.environ.get("MAINNET_WALLET_PRIVATE_KEY")
        key = os.environ.get("MAINNET_API_KEY")
        missing = [
            name
            for name, val in (
                ("MAINNET_WALLET_PRIVATE_KEY", pk),
                ("MAINNET_API_KEY", key),
            )
            if not val
        ]
        if missing:
            raise RuntimeError(
                "mainnet selected but not configured: missing " + ", ".join(missing) + ". "
                "Set the mainnet credentials (never the testnet key) to trade real money."
            )
        return pk, key  # type: ignore[return-value]  # narrowed by the missing-check above
    return (
        os.environ.get("TESTNET_WALLET_PRIVATE_KEY") or "",
        os.environ.get("TESTNET_API_KEY") or "",
    )


def start(
    db_path: str, base_url: str, *, allow_trades: bool = False, network: str | None = None
) -> dict:
    pid_file, log_file = _paths(db_path)

    if is_healthy(base_url):
        _, pid = daemon.status(pid_file)
        return {"running": True, "healthy": True, "pid": pid, "base_url": base_url,
                "message": "sidecar already running"}

    running, pid = daemon.status(pid_file)
    if running:
        return {"running": True, "healthy": False, "pid": pid, "base_url": base_url,
                "message": "sidecar process is still starting…"}

    d = svc_dir()
    if not (d / "src" / "server.ts").exists():
        raise FileNotFoundError(f"sidecar source not found at {d}")
    if not (d / "node_modules").exists():
        raise RuntimeError(f"sidecar dependencies missing — run `npm install` in {d}")

    env = os.environ.copy()
    port = _port(base_url)
    if port:
        env["SERVICE_PORT"] = port
    # Always set, like ALLOW_MAINNET below, so the harness env or .env can't switch trades on.
    env["ALLOW_TRADES"] = "1" if allow_trades else "0"

    # Network selection + matching credentials. We inject DELPHI_NETWORK / WALLET_PRIVATE_KEY
    # / DELPHI_API_ACCESS_KEY into the CHILD env. Node's --env-file does NOT override values
    # already present in the process env (process env wins), so these override the .env file
    # — that's what makes the testnet⇄mainnet UI swap work. Secrets never cross the wire: the
    # /sidecar/start request carries only the `network` label, and the key material is read
    # from the harness's own env by name and handed to the child we spawn.
    net = (network or os.environ.get("DELPHI_NETWORK") or "testnet").lower()
    if net not in ("testnet", "mainnet"):
        raise RuntimeError(f"unknown network: {net!r} (expected 'testnet' or 'mainnet')")
    pk, key = _resolve_creds(net)  # fail-closed: raises if mainnet is requested but unconfigured
    env["DELPHI_NETWORK"] = net
    # Always set the SDK's fixed names explicitly so the resolved (per-network) values win over
    # anything inherited (os.environ.copy()/--env-file) — so the testnet key can NEVER bleed onto a
    # mainnet child. This is also why the child's env.ts alias shim is a no-op on this path.
    env["WALLET_PRIVATE_KEY"] = pk
    env["DELPHI_API_ACCESS_KEY"] = key
    # Mainnet real trades are fail-closed: the child only permits them if the operator set
    # ALLOW_MAINNET=1 in the harness env (distinct from ALLOW_TRADES). Always set, never left
    # out: --env-file fills any name missing here, so an omitted value would let `.env`'s
    # ALLOW_MAINNET=1 reach the child even when the harness has mainnet off.
    allowed = net == "mainnet" and os.environ.get("ALLOW_MAINNET") == "1"
    env["ALLOW_MAINNET"] = "1" if allowed else "0"

    argv = ["node"]
    env_file = repo_root() / ".env"
    if env_file.exists():  # let node load the sidecar's secrets itself
        argv.append(f"--env-file={env_file}")
    argv += ["--import", "tsx", "src/server.ts"]

    log_file.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_file, "a", buffering=1)  # noqa: SIM115 — handed to the child
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(d),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
    finally:
        log.close()
    daemon.write_pid(pid_file, proc.pid)
    return {"running": True, "healthy": False, "pid": proc.pid, "base_url": base_url,
            "message": "sidecar starting — balances appear once it is up (a few seconds)"}


def stop(db_path: str, base_url: str) -> dict:
    pid_file, _ = _paths(db_path)
    stopped, pid = daemon.stop(pid_file)
    return {"running": False, "healthy": False, "pid": pid, "base_url": base_url,
            "message": "stopped" if stopped else "not running"}
