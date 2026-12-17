import json
import os
import re
import secrets
from pathlib import Path
from typing import Optional

from harness.api.sidecar import repo_root
from harness.delphi.preflight import is_configured

"""
Dashboard-owned credential store, so a user can set their wallet/API keys from the UI
instead of hand-editing `.env`.

This is a SEPARATE wire from the protected harness<->sidecar boundary: the browser POSTs
secrets here, we set them into THIS process's os.environ (so the next preflight / sidecar
spawn reads them by name, exactly as if they'd come from `.env`) and persist them to a
git-ignored `data/credentials.json` (mode 0600). The sidecar still reads its own creds from
its injected env — `/sidecar/start` carries only the network label + booleans, unchanged.

Precedence: a value saved in the dashboard is the one the dashboard uses, now and after a
restart. `.env` and the shell supply only the names nobody has saved here. The other order
(`.env` first) made the setup screen loop: a key saved there was replaced by the `.env` one
at the next start, so a rejected key in `.env` brought the screen back every time.

The real-money settings in `_GUARDED` are the exception: when the dashboard and the
environment disagree, neither wins. ALLOW_MAINNET becomes "0", and a wallet key is dropped so
that network reads as unconfigured, until the two sources agree. Otherwise an old "allow" or
an old key saved here would silently beat the `.env` the operator just edited.
"""

# Every env-level setting the Credentials page manages: name -> (group, label, kind). The names
# are the SAME ones the rest of the harness reads, so readers/writers stay name-driven and the
# store can't drift from `_resolve_creds`/preflight. `kind` drives validation and masking:
# "secret"/"wallet_key" values are never returned over HTTP, only "set" + their last 4 chars.
SETTINGS: dict[str, tuple[str, str, str]] = {
    "OPENROUTER_API_KEY": ("LLM providers", "OpenRouter API key", "secret"),
    "OPENROUTER_MODEL": ("LLM providers", "Default OpenRouter model", "text"),
    "TESTNET_API_KEY": ("Delphi testnet", "Testnet API access key", "secret"),
    "TESTNET_WALLET_PRIVATE_KEY": ("Delphi testnet", "Testnet wallet private key", "wallet_key"),
    "TESTNET_WALLET_ADDRESS": ("Delphi testnet", "Testnet wallet address", "address"),
    "MAINNET_API_KEY": ("Delphi mainnet", "Mainnet API access key", "secret"),
    "MAINNET_WALLET_PRIVATE_KEY": ("Delphi mainnet", "Mainnet wallet private key", "wallet_key"),
    "MAINNET_WALLET_ADDRESS": ("Delphi mainnet", "Mainnet wallet address", "address"),
    "ALLOW_MAINNET": ("Delphi mainnet", "Allow real-money mainnet trades", "flag"),
    "DELPHI_NETWORK": ("Endpoints", "Default network", "network"),
    "DELPHI_SUBGRAPH_URL": ("Endpoints", "Delphi subgraph URL", "url"),
}
ENV_NAMES = tuple(SETTINGS)
_SECRET_KINDS = ("secret", "wallet_key")
_ADDRESS_RE = re.compile(r"0[xX][0-9a-fA-F]{40}\Z")

# Names whose value comes from the real env (exported / `--env-file .env`) because nothing is
# saved for them in the dashboard. The Credentials page marks them "from .env".
_EXTERNAL: set[str] = set()

_GUARDED = ("ALLOW_MAINNET", "MAINNET_WALLET_PRIVATE_KEY", "TESTNET_WALLET_PRIVATE_KEY")
# The guarded values the environment gave at startup, and the guarded names where that value
# and the saved one disagree (so the safe value is in force and the Credentials page says so).
_ENV_GUARDED: dict[str, str] = {}
_CONFLICTS: set[str] = set()

# 64 hex chars, with an OPTIONAL 0x prefix — a raw private key is just 32 bytes; the prefix is
# conventional and the SDK accepts the key either way (MetaMask exports it without 0x). We only
# sanity-check the shape to catch a truncated/typo'd key; the value is stored exactly as given.
_WALLET_KEY_RE = re.compile(r"(?:0[xX])?[0-9a-fA-F]{64}\Z")


def store_path() -> Path:
    """`data/credentials.json` at the repo root — next to the sqlite db, already git-ignored."""
    return repo_root() / "data" / "credentials.json"


def read_store() -> dict[str, str]:
    """The raw persisted dict (internal — NEVER returned over HTTP). Tolerates a missing or
    corrupt file by returning {} so a bad store can't crash boot or an endpoint."""
    path = store_path()
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Keep only the names we manage, coerced to str — never trust arbitrary file content.
    return {k: str(v) for k, v in data.items() if k in ENV_NAMES and v is not None}


def _same(name: str, a: str, b: str) -> bool:
    """Whether two values of `name` mean the same thing. A wallet key with and without 0x, or in
    another letter case, is the same key."""
    if SETTINGS[name][2] == "wallet_key":
        a, b = (v.strip().lower().removeprefix("0x") for v in (a, b))
    return a.strip() == b.strip()


def _apply_safe_value(name: str) -> None:
    if name == "ALLOW_MAINNET":
        os.environ[name] = "0"
    else:
        os.environ.pop(name, None)


def load_into_environ() -> None:
    """Put the saved values into os.environ at startup. A saved value replaces one from `.env`
    or the shell; names with nothing saved keep whatever the environment gave them. A guarded
    name whose two values disagree gets the safe value instead (see the module docstring)."""
    saved = {name: val for name, val in read_store().items() if val}
    _EXTERNAL.clear()
    _EXTERNAL.update(n for n in ENV_NAMES if os.environ.get(n) and n not in saved)
    _ENV_GUARDED.clear()
    _ENV_GUARDED.update({n: os.environ[n] for n in _GUARDED if os.environ.get(n)})
    _CONFLICTS.clear()
    _CONFLICTS.update(
        n for n in _GUARDED if n in saved and n in _ENV_GUARDED
        and not _same(n, saved[n], _ENV_GUARDED[n])
    )
    os.environ.update({n: v for n, v in saved.items() if n not in _CONFLICTS})
    for name in _CONFLICTS:
        _apply_safe_value(name)


def _check_guarded(name: str, value: str) -> None:
    """Refuse a dashboard save that would put a guarded setting at odds with the environment,
    unless it is switching mainnet off, which is always allowed."""
    env_val = _ENV_GUARDED.get(name)
    if env_val is None or _same(name, value, env_val):
        return
    if name == "ALLOW_MAINNET":
        if value == "0":
            return
        raise ValueError(
            "Real-money mainnet trading is switched off in .env or the shell (ALLOW_MAINNET). "
            "Change it there to switch it on."
        )
    raise ValueError(
        f"{SETTINGS[name][1]}: a different key is set in .env or the shell. "
        "Change or remove it there, or save the same key here."
    )


def write_store(values: dict[str, str]) -> None:
    """Merge `values` into the store and write atomically with mode 0600. Empty/None values
    delete the key. `data/` is created if missing; perms are re-applied on every write."""
    merged = read_store()
    for name, val in values.items():
        if name not in ENV_NAMES:
            continue
        if val:
            merged[name] = val
        else:
            merged.pop(name, None)

    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    # Open with 0600 from the start so the secret never briefly exists world-readable.
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(merged, f, indent=2, sort_keys=True)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def validate_wallet_key(s: str) -> None:
    """Raise ValueError unless `s` is a well-formed private key — 64 hex chars, with or without a
    0x prefix. Shape only (catches a truncated/mistyped key); funding and on-chain validity are
    the sidecar's / preflight's job."""
    if not _WALLET_KEY_RE.match(s.strip()):
        raise ValueError("wallet private key must be 64 hex characters (a 0x prefix is optional)")


def generate_testnet_wallet() -> str:
    """A fresh throwaway testnet private key (0x + 64 hex). NOT persisted — the caller saves it
    via save_credentials if they keep it. The derived address surfaces from the sidecar /health
    once it starts (no key derivation here, no new sidecar route)."""
    return "0x" + secrets.token_hex(32)


def validate_setting(name: str, value: str) -> str:
    """Return the normalized value or raise ValueError. Messages name the field and the expected
    FORMAT, never the value, so they're safe to surface."""
    kind = SETTINGS[name][2]
    label = SETTINGS[name][1]
    if kind == "wallet_key":
        validate_wallet_key(value)
    elif kind == "address" and not _ADDRESS_RE.match(value):
        raise ValueError(f"{label} must be 0x followed by 40 hex characters")
    elif kind == "flag":
        if value not in ("0", "1"):
            raise ValueError(f"{label} must be 0 or 1")
    elif kind == "network":
        value = value.lower()
        if value not in ("testnet", "mainnet"):
            raise ValueError(f"{label} must be testnet or mainnet")
    elif kind == "url" and not value.startswith(("http://", "https://")):
        raise ValueError(f"{label} must start with http:// or https://")
    return value


def save_settings(values: dict[str, Optional[str]]) -> None:
    """Validate, set os.environ (so the very next preflight/sidecar-start/run sees the values),
    and persist. Empty/None fields are left UNCHANGED, never wiped. All fields are validated
    before anything is written, so a bad field can't leave a half-applied save. Raises
    ValueError on an unknown name or a malformed value (-> 422)."""
    staged: dict[str, str] = {}
    for name, value in values.items():
        if name not in SETTINGS:
            raise ValueError(f"unknown setting: {name}")
        value = (value or "").strip()
        if value:
            staged[name] = validate_setting(name, value)
            if name in _GUARDED:
                _check_guarded(name, staged[name])
    os.environ.update(staged)
    write_store(staged)
    _EXTERNAL.difference_update(staged)  # saved here now, so no longer "from .env"
    for name in staged:
        if name in _ENV_GUARDED and not _same(name, staged[name], _ENV_GUARDED[name]):
            _CONFLICTS.add(name)  # only ALLOW_MAINNET="0" gets past _check_guarded to here
        else:
            _CONFLICTS.discard(name)


def save_credentials(
    *,
    testnet_api_key: Optional[str] = None,
    testnet_wallet_key: Optional[str] = None,
    mainnet_api_key: Optional[str] = None,
    mainnet_wallet_key: Optional[str] = None,
    openrouter_api_key: Optional[str] = None,
    allow_mainnet: Optional[bool] = None,
) -> None:
    """The setup form's save: `allow_mainnet` is tri-state (True->"1", False->"0",
    None->unchanged); everything else follows save_settings' leave-empty-unchanged rule."""
    save_settings({
        "TESTNET_API_KEY": testnet_api_key,
        "TESTNET_WALLET_PRIVATE_KEY": testnet_wallet_key,
        "MAINNET_API_KEY": mainnet_api_key,
        "MAINNET_WALLET_PRIVATE_KEY": mainnet_wallet_key,
        "OPENROUTER_API_KEY": openrouter_api_key,
        "ALLOW_MAINNET": None if allow_mainnet is None else ("1" if allow_mainnet else "0"),
    })


def mask(value: str) -> str:
    """Last 4 chars only, and nothing at all for short values (where 4 chars is most of it)."""
    return "••••" + value[-4:] if len(value) >= 12 else "••••"


def list_settings() -> list[dict]:
    """Every managed setting for the Credentials page. Secret values are reduced to `mask()`;
    non-secret ones (addresses, URLs, model, network) are shown as-is."""
    out = []
    for name, (group, label, kind) in SETTINGS.items():
        val = os.environ.get(name) or ""
        out.append({
            "name": name, "group": group, "label": label, "kind": kind,
            "secret": kind in _SECRET_KINDS, "set": bool(val),
            "value": (mask(val) if kind in _SECRET_KINDS else val) if val else None,
            "env_override": name in _EXTERNAL,
            "conflict": name in _CONFLICTS,
        })
    return out


def configured_status() -> dict[str, bool]:
    """Booleans only — NEVER secret values. Reuses preflight.is_configured so the dashboard's
    notion of 'configured' can't diverge from the launch gate or the network selector."""
    return {
        "testnet_configured": is_configured("testnet"),
        "mainnet_configured": is_configured("mainnet"),
        "openrouter_configured": bool(os.environ.get("OPENROUTER_API_KEY")),
        "mainnet_allowed": os.environ.get("ALLOW_MAINNET") == "1",
    }
