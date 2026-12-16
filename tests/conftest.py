import pytest

from harness.api import credentials

"""
Shared test fixtures.

Keep the suite hermetic with respect to the dashboard credential store: `create_app()` calls
`credentials.load_into_environ()` at startup, which reads `data/credentials.json` if present.
On a developer machine that file holds REAL keys saved via the dashboard — without this, those
keys would leak into `os.environ` during tests and break anything that asserts on an unset
credential (e.g. the guide's 503-when-no-key path). Point the store at a per-test tmp path so
load_into_environ finds nothing, unless a test overrides it (the credential tests set their own).
"""


@pytest.fixture(autouse=True)
def _isolate_credentials_store(tmp_path, monkeypatch):
    monkeypatch.setattr(credentials, "store_path", lambda: tmp_path / "credentials.json")
    # What one test's startup recorded about .env must not refuse another test's save.
    monkeypatch.setattr(credentials, "_ENV_GUARDED", {})
    monkeypatch.setattr(credentials, "_CONFLICTS", set())
    # Keep TestClient lifespan from starting the dashboard settle daemon (hits sidecar).
    monkeypatch.setenv("DASHBOARD_SETTLE_LOOP", "0")


@pytest.fixture(autouse=True)
def _no_model_price_network(monkeypatch):
    # The benchmark cost estimate reads model prices from OpenRouter's public list. Tests
    # get "no prices known" unless they pass or patch their own.
    from harness.llm import openrouter_client

    monkeypatch.setattr(openrouter_client, "list_openrouter_prices", lambda **kw: {})


@pytest.fixture(autouse=True)
def _no_reference_price_network(monkeypatch):
    # Runner tests must not call Yahoo/CoinGecko; a test that wants a price passes `get=`
    # or patches this itself.
    from harness import reference_prices

    def offline(url, **kw):
        raise RuntimeError("network disabled in tests")

    monkeypatch.setattr(reference_prices, "_get", offline)
