import re

import pytest
from sqlmodel import Session, select

from harness.benchmark.models import BenchmarkRules
from harness.benchmark.rounds import replay_portfolio, run_opening_round, to_probabilities
from harness.llm.base import LLMAuthError, LLMError
from harness.store.models import Run, Step, Trade
from tests.benchmark_helpers import (
    ScriptedLLM,
    Sidecar,
    addr,
    hold_everything,
    make_benchmark,
    market,
    reply,
)

"""The opening round: every contestant is asked about every market at one shared reading,
and a bet fills at that reading under the benchmark's shared rules."""

MARKETS = [market(1, hours=10), market(2, hours=20, probs=[0.30, 0.70]), market(3, hours=30)]


def _run(db_path, repo, sidecar, benchmark_id, llms: dict[str, ScriptedLLM]):
    return run_opening_round(
        benchmark_id,
        repo=repo,
        live=sidecar,
        db_path=db_path,
        llm_for=lambda contestant, config: llms[contestant.label],
    )


def _by(store, benchmark_id) -> dict[tuple[str, str], object]:
    """(label, market address) -> forecast row."""
    labels = {c.contestant_id: c.label for c in store.contestants(benchmark_id)}
    return {(labels[f.contestant_id], f.market_address): f for f in store.forecasts(benchmark_id)}


def test_every_contestant_gets_byte_identical_prompts_and_the_same_readings(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}

    assert _run(db_path, repo, sidecar, bid, llms) == "watching"

    # Same strategy and no trades: the two contestants were sent exactly the same text.
    assert llms["A"].calls == llms["B"].calls
    assert len(llms["A"].calls) == 3
    forecasts = _by(store, bid)
    for m in MARKETS:
        assert forecasts[("A", m.id)].reading_id == forecasts[("B", m.id)].reading_id
    # One reading per market, each market asked about once, soonest close first.
    readings = store.readings(bid)
    assert [r.market_address for r in readings] == [addr(1), addr(2), addr(3)]
    assert {r.kind for r in readings} == {"opening"}
    system, user = llms["A"].calls[1]
    assert "Will event 2 happen?" in user and "Will event 1 happen?" not in user
    assert "implied_prob=0.3000" in user and "Markets still to come after this one: 1." in user
    assert "Resolves Yes if event 2 happens." in user
    bench = store.get_benchmark(bid)
    assert bench.status == "watching" and bench.opened_at is not None
    assert store.get_snapshot(bench.snapshot_id).locked


def test_a_bet_fills_at_the_reading_and_only_changes_its_own_contestant(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)

    def a(address, prompt):
        if address == addr(1):
            return reply([0.60, 0.40], action="buy", market_address=addr(1), outcome_idx=0, size_usdc=20)
        return reply([0.5, 0.5])

    llms = {"A": ScriptedLLM(a), "B": ScriptedLLM(hold_everything())}
    _run(db_path, repo, sidecar, bid, llms)

    forecasts = _by(store, bid)
    bought = forecasts[("A", addr(1))]
    assert bought.status == "filled" and bought.action == "buy"
    assert bought.fill_usdc == pytest.approx(20.0) and bought.fill_price == 0.40
    assert bought.shares == pytest.approx(50.0)  # 20 USDC at the reading's 0.40
    assert bought.probabilities_json == [0.6, 0.4]
    assert forecasts[("B", addr(1))].status == "hold"

    # A's later prompts show the money it spent; B's are untouched by A's trade.
    assert "Trading budget left: 130.00 USDC of 150.00" in llms["A"].calls[1][1]
    assert "Trading budget left: 150.00 USDC of 150.00" in llms["B"].calls[1][1]

    # The step and trade land in the ordinary trajectory tables, one run per contestant.
    with Session(repo.engine) as s:
        runs = s.exec(select(Run)).all()
        trades = s.exec(select(Trade)).all()
        steps = s.exec(select(Step)).all()
    assert len(runs) == 2 and {r.status for r in runs} == {"completed"}
    assert {r.wake_reason for r in runs} == {"benchmark"} and all(r.mode == "paper" for r in runs)
    assert len({r.agent_name for r in runs}) == 2  # each contestant has its own paper book
    assert len(steps) == 6 and len(trades) == 1
    assert trades[0].status == "filled" and trades[0].simulated and trades[0].fill_usdc == pytest.approx(20.0)
    assert sum(r.model_calls or 0 for r in runs) == 6


def test_the_search_limit_is_told_to_the_model_and_sent_with_the_call(tmp_path):
    def asked(folder, rules, *, stored_before_the_setting=False):
        folder.mkdir()
        db_path, repo, store, sidecar, bid = make_benchmark(folder, MARKETS, rules=rules)
        if stored_before_the_setting:
            old = dict(store.get_benchmark(bid).rules_json)
            del old["max_searches_per_call"], old["max_rechecks_per_market"]
            store.update_benchmark(bid, rules_json=old)
        llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
        _run(db_path, repo, sidecar, bid, llms)
        assert llms["A"].settings == llms["B"].settings  # the same for every contestant
        return llms["A"].web_search[0], llms["A"].settings[0], llms["A"].calls[0][1]

    on, sent, prompt = asked(tmp_path / "three", BenchmarkRules(max_searches_per_call=3))
    assert on and sent["web_search_max_uses"] == 3
    assert sent["web_search_max_total_results"] == 15  # room for three searches of five results
    assert "You may make at most 3 web searches in this call." in prompt

    on, sent, prompt = asked(tmp_path / "one", BenchmarkRules(max_searches_per_call=1))
    assert sent["web_search_max_uses"] == 1 and "at most 1 web search in this call." in prompt

    on, sent, prompt = asked(tmp_path / "off", BenchmarkRules(web_search=False))
    assert not on and sent["web_search_max_uses"] is None and "You may make at most" not in prompt

    # A benchmark started before the setting existed keeps running without a limit.
    on, sent, prompt = asked(tmp_path / "old", BenchmarkRules(), stored_before_the_setting=True)
    assert on and sent["web_search_max_uses"] is None
    assert sent["web_search_max_total_results"] == 10 and "You may make at most" not in prompt


def test_shared_rules_position_cap_budget_and_minimum_edge(tmp_path):
    rules = BenchmarkRules(budget_usdc=60.0, max_position_usdc=50.0, min_edge=0.10)
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS, rules=rules)

    def a(address, prompt):
        if address == addr(1):
            # 0.45 against a price of 0.40: an edge of 0.05, under the shared 0.10
            return reply([0.45, 0.55], action="buy", market_address=addr(1), outcome_idx=0, size_usdc=5)
        if address == addr(2):  # asks for far more than the largest position
            return reply([0.80, 0.20], action="buy", market_address=addr(2), outcome_idx=0, size_usdc=500)
        # only 10 of the 60 budget is left
        return reply([0.80, 0.20], action="buy", market_address=addr(3), outcome_idx=0, size_usdc=50)

    llms = {"A": ScriptedLLM(a), "B": ScriptedLLM(hold_everything())}
    _run(db_path, repo, sidecar, bid, llms)

    f = _by(store, bid)
    refused = f[("A", addr(1))]
    assert refused.status == "rejected" and "edge" in refused.reason
    assert refused.probabilities_json == [0.45, 0.55]  # the forecast still counts
    assert f[("A", addr(2))].fill_usdc == pytest.approx(50.0)
    assert f[("A", addr(3))].status == "filled"
    assert f[("A", addr(3))].fill_usdc == pytest.approx(10.0, abs=0.02)
    assert "A buy with less edge than edge_threshold" in llms["A"].calls[0][1]
    assert "edge_threshold: 0.1" in llms["A"].calls[0][1]


def test_bad_bets_are_refused_and_bad_replies_leave_no_forecast(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)

    def a(address, prompt):
        if address == addr(1):  # names another market than the one asked about
            return reply([0.9, 0.1], action="buy", market_address=addr(2), outcome_idx=0, size_usdc=10)
        if address == addr(2):  # sells shares it does not hold
            return reply([0.1, 0.9], action="sell", market_address=addr(2), outcome_idx=0, size_usdc=10)
        return "I think it will probably happen."  # never valid JSON

    llms = {"A": ScriptedLLM(a), "B": ScriptedLLM(hold_everything())}
    _run(db_path, repo, sidecar, bid, llms)

    f = _by(store, bid)
    assert f[("A", addr(1))].status == "rejected" and "different market" in f[("A", addr(1))].reason
    assert f[("A", addr(2))].status == "rejected" and "no open position" in f[("A", addr(2))].reason
    unreadable = f[("A", addr(3))]
    assert unreadable.status == "hold" and unreadable.probabilities_json is None
    assert len(llms["A"].calls) == 4  # the unreadable reply was retried once


def test_a_market_that_cannot_be_asked_about_is_left_out_for_everyone(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)
    sidecar.set_status(addr(2), "closed")
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}

    assert _run(db_path, repo, sidecar, bid, llms) == "watching"

    dropped = store.get_benchmark(bid).dropped_json
    assert [d["market_address"] for d in dropped] == [addr(2)] and "no longer open" in dropped[0]["reason"]
    assert all(len(llm.calls) == 2 for llm in llms.values())
    assert {f.market_address for f in store.forecasts(bid)} == {addr(1), addr(3)}


def test_a_price_read_that_fails_once_is_retried(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)
    sidecar.hide_prices(addr(1))
    sidecar.price_failures[addr(1)] = 1
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
    _run(db_path, repo, sidecar, bid, llms)
    assert store.get_benchmark(bid).dropped_json == []
    assert store.readings(bid)[0].implied_probabilities_json == [0.40, 0.60]


def test_a_contestant_at_its_spend_cap_is_asked_nothing_more(tmp_path):
    rules = BenchmarkRules(spend_cap_usd=1.0)
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS, rules=rules)
    # A's calls cost 0.60 each: after one call the next would pass the 1.00 cap.
    llms = {"A": ScriptedLLM(hold_everything(), cost=0.60), "B": ScriptedLLM(hold_everything(), cost=0.01)}
    _run(db_path, repo, sidecar, bid, llms)

    assert len(llms["A"].calls) == 1 and len(llms["B"].calls) == 3
    f = _by(store, bid)
    assert f[("A", addr(1))].status == "hold"
    assert f[("A", addr(2))].status == "skipped" and f[("A", addr(3))].status == "skipped"
    by_label = {c.label: c for c in store.contestants(bid)}
    assert by_label["A"].status == "capped" and "spend_cap" in by_label["A"].note
    assert by_label["B"].status == "ok"
    spend = store.contestant_spend([c.contestant_id for c in by_label.values()])
    assert spend[by_label["A"].contestant_id]["spend_usd"] == pytest.approx(0.60)
    assert spend[by_label["B"].contestant_id]["model_calls"] == 3


def test_a_failed_model_call_costs_one_market_not_the_round(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)

    def a(address, prompt):
        if address == addr(2):
            raise LLMError("upstream 502")
        return reply([0.5, 0.5])

    llms = {"A": ScriptedLLM(a), "B": ScriptedLLM(hold_everything())}
    assert _run(db_path, repo, sidecar, bid, llms) == "watching"
    f = _by(store, bid)
    assert f[("A", addr(2))].status == "failed" and "502" in f[("A", addr(2))].reason
    assert f[("A", addr(3))].status == "hold" and f[("B", addr(2))].status == "hold"


@pytest.mark.parametrize(
    "failure",
    [LLMAuthError("Error code: 401 - Incorrect API key provided"), LLMError("404 No endpoints found")],
)
def test_a_model_that_cannot_be_called_stops_the_benchmark_after_the_first_market(tmp_path, failure):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)

    def a(address, prompt):
        raise failure

    llms = {"A": ScriptedLLM(a), "B": ScriptedLLM(hold_everything())}
    assert _run(db_path, repo, sidecar, bid, llms) == "failed"
    bench = store.get_benchmark(bid)
    assert bench.status == "failed" and bench.ended_at is not None
    assert bench.error.startswith("Stopped after the first market: A could not be called")
    assert str(failure) in bench.error
    # B answered the first market and was asked nothing more.
    assert len(llms["B"].calls) == 1
    assert {f.market_address for f in store.forecasts(bid)} == {store.forecasts(bid)[0].market_address}


def test_the_wrong_network_fails_the_benchmark_before_any_call(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)
    sidecar._network = "testnet"
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
    assert _run(db_path, repo, sidecar, bid, llms) == "failed"
    bench = store.get_benchmark(bid)
    assert bench.status == "failed" and "testnet" in bench.error
    assert llms["A"].calls == [] and store.forecasts(bid) == []


def test_one_contestant_alone_and_different_strategies(tmp_path):
    contestants = [
        {"label": "careful", "model_identifier": "lab/model-a", "archetype": "research_value"},
        {"label": "plain", "model_identifier": "lab/model-a", "archetype": "default"},
    ]
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS, contestants=contestants)
    llms = {"careful": ScriptedLLM(hold_everything()), "plain": ScriptedLLM(hold_everything())}
    _run(db_path, repo, sidecar, bid, llms)
    # The strategy's own prompt is used, but the minimum edge is the benchmark's shared one.
    assert llms["careful"].calls[0][0] != llms["plain"].calls[0][0]
    for llm in llms.values():
        assert re.search(r"edge_threshold: 0\.05\b", llm.calls[0][1])

    solo = tmp_path / "solo"
    solo.mkdir()
    db_path, repo, store, sidecar, bid = make_benchmark(
        solo, MARKETS, contestants=[{"label": "only", "model_identifier": "lab/m", "archetype": "default"}]
    )
    only = ScriptedLLM(hold_everything())
    assert _run(db_path, repo, sidecar, bid, {"only": only}) == "watching"
    assert len(only.calls) == 3


def test_a_benchmark_stored_under_a_strategys_old_name_still_runs(tmp_path):
    # Benchmarks created before "base" was renamed keep "base" in the database. They must
    # still be asked, with the same strategy text, and show the strategy's name today.
    from harness.benchmark import service

    contestants = [{"label": "old", "model_identifier": "lab/model-a", "archetype": "base"}]
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS, contestants=contestants)
    old = ScriptedLLM(hold_everything())
    assert _run(db_path, repo, sidecar, bid, {"old": old}) == "watching"
    assert old.calls[0][0].startswith("You are a baseline prediction-market trader")
    standings = service.results(store, store.get_benchmark(bid))["standings"]
    assert [s["archetype"] for s in standings if not s["baseline"]] == ["active_trader"]


def test_estimates_become_one_probability_per_outcome():
    assert to_probabilities({0: 0.7, 1: 0.3}, 2) == [0.7, 0.3]
    assert to_probabilities({0: 0.7}, 2) == [0.7, 0.3]          # the other side follows
    assert to_probabilities({0: 0.6, 1: 0.6}, 2) == [0.5, 0.5]  # rescaled to sum to 1
    assert to_probabilities({0: 0.5, 1: 0.3}, 3) is None        # an outcome is missing
    assert to_probabilities({0: 1.4, 1: 0.1}, 2) is None        # not a probability
    assert to_probabilities(None, 2) is None


def test_the_paper_book_is_rebuilt_from_filled_bets(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)

    def a(address, prompt):
        if address == addr(1):
            return reply([0.7, 0.3], action="buy", market_address=addr(1), outcome_idx=0, size_usdc=40)
        return reply([0.5, 0.5])

    _run(db_path, repo, sidecar, bid, {"A": ScriptedLLM(a), "B": ScriptedLLM(hold_everything())})
    a_id = next(c.contestant_id for c in store.contestants(bid) if c.label == "A")
    book = replay_portfolio(150.0, store.forecasts(bid, a_id))
    assert book.cash == pytest.approx(110.0)
    assert book.position_shares(addr(1), 0) == pytest.approx(100.0)


def test_stop_pressed_during_the_last_market_stops_the_benchmark(tmp_path):
    import threading

    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS)
    stop = threading.Event()

    def press_stop_on_the_last_market(address, prompt):
        if address == addr(3):
            stop.set()
        return reply([0.5, 0.5])

    llms = {"A": ScriptedLLM(press_stop_on_the_last_market), "B": ScriptedLLM(hold_everything())}
    status = run_opening_round(
        bid, repo=repo, live=sidecar, db_path=db_path,
        llm_for=lambda contestant, config: llms[contestant.label], stop_event=stop,
    )

    assert status == "stopped"
    bench = store.get_benchmark(bid)
    assert bench.status == "stopped" and bench.ended_at is not None and bench.opened_at is None
    with Session(repo.engine) as s:
        assert {r.status for r in s.exec(select(Run)).all()} == {"stopped"}
