import json
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from harness.benchmark.models import BenchmarkRules
from harness.benchmark.snapshot import SnapshotRequest, generate
from harness.benchmark.store import BenchmarkStore
from harness.delphi.client import DelphiError, Market, Prices
from harness.delphi.mock import MockDelphiClient
from harness.llm.base import CompletionResult
from harness.store.repository import Repository

"""Shared builders for the benchmark tests: markets, a mainnet-like mock sidecar, scripted
models and a ready benchmark."""


def addr(i: int) -> str:
    return "0x" + f"{i:040x}"


def market(
    i: int,
    *,
    category: str = "crypto",
    hours: float = 24.0,
    probs: Optional[list[float]] = None,
    priced: bool = True,
    status: str = "open",
) -> Market:
    probs = probs if probs is not None else [0.40, 0.60]
    closes = datetime.now(timezone.utc) + timedelta(hours=hours)
    return Market(
        id=addr(i),
        status=status,
        category=category,
        question=f"Will event {i} happen?",
        outcomes=["Yes", "No"],
        spot_prices=list(probs) if priced else None,
        implied_probabilities=list(probs) if priced else None,
        verifiable=True,
        market_url=f"https://delphi.example/markets/{i}",
        prompt_context=f"Resolves Yes if event {i} happens.",
        data_sources=[f"https://example.org/source/{i}"],
        resolves_at=closes.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


class Sidecar(MockDelphiClient):
    """The mock sidecar on mainnet, with prices that can be made to fail a set number of
    times per market (the RPC misses the real one has)."""

    def __init__(self, markets: list[Market], *, price_failures: Optional[dict[str, int]] = None):
        super().__init__(markets, network="mainnet")
        self.hidden: dict[str, list[float]] = {}
        self.price_failures = dict(price_failures or {})
        self.price_calls: list[str] = []

    def hide_prices(self, market_id: str) -> None:
        """The list call returns this market unpriced; get_prices still knows the price."""
        m = self._markets[market_id]
        self.hidden[market_id] = list(m.implied_probabilities or [])
        self._markets[market_id] = m.model_copy(update={"spot_prices": None, "implied_probabilities": None})

    def set_prices(self, market_id: str, probs: list[float]) -> None:
        self._markets[market_id] = self._markets[market_id].model_copy(
            update={"spot_prices": list(probs), "implied_probabilities": list(probs)}
        )

    def set_status(self, market_id: str, status: str) -> None:
        self._markets[market_id] = self._markets[market_id].model_copy(update={"status": status})

    def set_winner(self, market_id: str, winner: int) -> None:
        self._markets[market_id] = self._markets[market_id].model_copy(
            update={"status": "settled", "winning_outcome_idx": winner}
        )

    def get_market(self, market_id: str, *, with_prices: bool = True) -> Market:
        return self._markets[market_id].model_copy(deep=True)

    def get_prices(self, market_id: str) -> Prices:
        self.price_calls.append(market_id)
        if self.price_failures.get(market_id, 0) > 0:
            self.price_failures[market_id] -= 1
            raise DelphiError("rpc_error", "RPC Request failed.", 502)
        m = self._markets[market_id]
        probs = self.hidden.get(market_id) or list(m.implied_probabilities or [])
        return Prices(
            market_address=market_id, spot_prices=probs, implied_probabilities=probs,
            outcomes=m.outcomes,
        )


def reply(
    estimates: list[float],
    *,
    action: str = "hold",
    market_address: Optional[str] = None,
    outcome_idx: int = 0,
    size_usdc: Optional[float] = None,
    reasoning: str = "because",
) -> str:
    body: dict = {
        "reasoning": reasoning,
        "estimates": {str(i): p for i, p in enumerate(estimates)},
        "action": action,
    }
    if action in ("buy", "sell"):
        body.update(market_address=market_address, outcome_idx=outcome_idx, size_usdc=size_usdc)
    return json.dumps(body)


def asked_market(user_prompt: str) -> str:
    """The market address a benchmark prompt asks about."""
    marker = "Use market_address "
    start = user_prompt.index(marker) + len(marker)
    return user_prompt[start : start + 42]


class ScriptedLLM:
    """Answers each call with `answer(market_address, user_prompt)` and records the calls."""

    def __init__(
        self,
        answer: Callable[[str, str], str],
        *,
        cost: float = 0.01,
        searches: int = 0,
    ):
        self.answer = answer
        self.cost = cost
        self.searches = searches  # web searches every call reports having made
        self.calls: list[tuple[str, str]] = []
        self.web_search: list[bool] = []
        self.settings: list[dict] = []  # the other keyword arguments of each call

    def complete(self, system, user, *, model_identifier, cache_prefix="", web_search=False, **kw):
        full = f"{cache_prefix}\n\n{user}" if cache_prefix else user
        self.calls.append((system, full))
        self.web_search.append(web_search)
        self.settings.append(kw)
        text = self.answer(asked_market(full), full)
        usage = {"prompt_tokens": 100, "completion_tokens": 20, "cost": self.cost}
        if self.searches:
            usage["server_tool_use"] = {"web_search_requests": self.searches}
        return CompletionResult(text=text, usage=usage, model=model_identifier)


def hold_everything(estimates: Optional[list[float]] = None) -> Callable[[str, str], str]:
    return lambda address, prompt: reply(estimates or [0.5, 0.5])


def make_benchmark(
    tmp_path,
    markets: list[Market],
    *,
    contestants: Optional[list[dict]] = None,
    rules: Optional[BenchmarkRules] = None,
    sidecar: Optional[Sidecar] = None,
):
    """A stored snapshot of `markets` and a benchmark on it. Returns
    (db_path, repo, store, sidecar, benchmark_id)."""
    db_path = str(tmp_path / "bench.db")
    repo = Repository.from_sqlite(db_path)
    store = BenchmarkStore(repo.engine)
    sidecar = sidecar or Sidecar(markets)
    snapshot_id = generate(
        sidecar,
        store,
        SnapshotRequest(count=max(5, len(markets)), closes_within_hours=None, choose_by="closes_soon"),
    )
    rules = rules or BenchmarkRules()
    count = len(store.snapshot_markets(snapshot_id))
    if rules.budget_usdc is None:
        rules = rules.model_copy(update={"budget_usdc": count * rules.max_position_usdc})
    benchmark_id = store.create_benchmark(
        name="test",
        snapshot_id=snapshot_id,
        network="mainnet",
        money="paper",
        rules=rules,
        contestants=contestants
        or [
            {"label": "A", "model_identifier": "lab/model-a", "archetype": "default"},
            {"label": "B", "model_identifier": "lab/model-b", "archetype": "default"},
        ],
    )
    return db_path, repo, store, sidecar, benchmark_id
