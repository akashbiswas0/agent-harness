#!/usr/bin/env python3
"""Start/stop a POOL of Delphi sidecars (leaderboard) — one per wallet in the
manifest. Operator/deploy tooling.

Each sidecar is the sidecar (services/delphi-svc) started on its own
SERVICE_PORT with its own wallet key. Private keys are read from the ENVIRONMENT
(source a git-ignored deploy/wallet-keys.env first) — NEVER from the manifest, which
holds only label -> base_url/network.

Per-label key convention: the wallet label upper-cased with every non-alphanumeric
character replaced by '_', suffixed '_WALLET_PRIVATE_KEY'. The optional per-label API
key uses '_API_KEY'. Example: label 'agent-1' -> AGENT_1_WALLET_PRIVATE_KEY (+ AGENT_1_API_KEY).

Usage (run from the repo root, with the harness venv active):
    source deploy/wallet-keys.env
    python deploy/leaderboard_pool.py start [--allow-trades] [--allow-mainnet]
    python deploy/leaderboard_pool.py status
    python deploy/leaderboard_pool.py stop
"""
import argparse
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from harness import wallets  # noqa: E402

SIDECAR_DIR = REPO_ROOT / "services" / "delphi-svc"
PID_FILE = REPO_ROOT / "deploy" / "pool.pids"
LOG_DIR = REPO_ROOT / "deploy" / "pool-logs"


def _env_key(label: str, suffix: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", label.upper()) + suffix


def _port(base_url: str) -> str:
    p = urlparse(base_url).port
    if not p:
        raise SystemExit(f"wallet base_url has no port: {base_url}")
    return str(p)


def _read_pids() -> list[tuple[str, int, str]]:
    if not PID_FILE.exists():
        return []
    out = []
    for line in PID_FILE.read_text().splitlines():
        parts = line.split()
        if len(parts) == 3:
            out.append((parts[0], int(parts[1]), parts[2]))
    return out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cmd_start(args: argparse.Namespace) -> int:
    manifest = wallets.load_manifest(args.manifest)
    if not manifest:
        raise SystemExit("no wallet manifest (configs/wallets.yaml or --manifest / $WALLET_MANIFEST)")
    if _read_pids():
        raise SystemExit(f"pool already running (see {PID_FILE}); stop it first")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for label, entry in manifest.items():
        net = entry.network.lower()
        wkey = os.environ.get(_env_key(label, "_WALLET_PRIVATE_KEY"))
        if not wkey:
            raise SystemExit(
                f"missing key for '{label}': set {_env_key(label, '_WALLET_PRIVATE_KEY')} "
                "(source deploy/wallet-keys.env)"
            )
        child = dict(os.environ)
        child["SERVICE_PORT"] = _port(entry.base_url)
        child["DELPHI_NETWORK"] = net
        # Feed the active network's name so the sidecar's env.ts shim maps it onto the
        # SDK's fixed WALLET_PRIVATE_KEY / DELPHI_API_ACCESS_KEY. Node's --env-file yields
        # to existing process env, so these per-wallet overrides win over .env.
        prefix = "MAINNET" if net == "mainnet" else "TESTNET"
        child[f"{prefix}_WALLET_PRIVATE_KEY"] = wkey
        akey = os.environ.get(_env_key(label, "_API_KEY"))
        if akey:
            child[f"{prefix}_API_KEY"] = akey
        # Always set both, so .env (loaded by --env-file) can't switch them on.
        child["ALLOW_TRADES"] = "1" if args.allow_trades else "0"
        child["ALLOW_MAINNET"] = "1" if args.allow_mainnet else "0"
        log = (LOG_DIR / f"{label}.log").open("a")
        proc = subprocess.Popen(
            ["npm", "run", "start:local"],
            cwd=str(SIDECAR_DIR),
            env=child,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        lines.append(f"{label} {proc.pid} {entry.base_url}")
        print(f"started {label} -> {entry.base_url} ({net}) pid={proc.pid}  log={LOG_DIR / (label + '.log')}")
    PID_FILE.write_text("\n".join(lines) + "\n")
    print(f"\npool up ({len(lines)} sidecars). status: python deploy/leaderboard_pool.py status")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    pids = _read_pids()
    if not pids:
        print("pool: not running")
        return 0
    for label, pid, base_url in pids:
        print(f"  {label:12s} pid={pid:<7d} {base_url}  {'alive' if _alive(pid) else 'DEAD'}")
    return 0


def cmd_stop(_: argparse.Namespace) -> int:
    pids = _read_pids()
    if not pids:
        print("pool: not running")
        return 0
    for label, pid, _base in pids:
        if _alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                print(f"stopped {label} (pid {pid})")
            except ProcessLookupError:
                pass
    time.sleep(1.0)
    PID_FILE.unlink(missing_ok=True)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Leaderboard sidecar pool launcher")
    p.add_argument("--manifest", default=None, help="path to the wallet manifest (default: configs/wallets.yaml)")
    sub = p.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("start", help="start one sidecar per wallet")
    ps.add_argument("--allow-trades", action="store_true", help="permit real /trade (testnet)")
    ps.add_argument("--allow-mainnet", action="store_true", help="permit real mainnet /trade")
    ps.set_defaults(func=cmd_start)
    sub.add_parser("status", help="show pool process status").set_defaults(func=cmd_status)
    sub.add_parser("stop", help="SIGTERM every pool sidecar").set_defaults(func=cmd_stop)
    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
