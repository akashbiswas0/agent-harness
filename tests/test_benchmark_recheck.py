from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from harness.benchmark import service
from harness.benchmark.models import BenchmarkRules
from harness.benchmark.rounds import run_opening_round
from harness.benchmark.watch import moved_by, poll_all, poll_benchmark, recheck_due, slot_open
from harness.store.models import Run, Step
from tests.benchmark_helpers import (
    ScriptedLLM,
    Sidecar,
    addr,
    hold_everything,
    make_benchmark,
    market,
    reply,
)

"""Re-checks: when a market's price moves, every contestant is asked about it again at one
new reading, at most twice per market, and a sell fills at that reading."""

# Market 1 closes in 10 hours, so its first half ends 5 hours after the opening round.
MARKETS = [market(1, hours=10), market(2, hours=20, probs=[0.30, 0.70]), market(3, hours=30)]


def _later(hours: float) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=hours)


def _opened(tmp_path, llms, *, rules=None, markets=MARKETS):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, markets, rules=rules)
    run_opening_round(
        bid, repo=repo, live=sidecar, db_path=db_path,
        llm_for=lambda contestant, config: llms[contestant.label],
    )
    return db_path, repo, store, sidecar, bid


def _poll(db_path, repo, sidecar, bid, llms, *, hours: float, **kw):
    return poll_benchmark(
        bid, repo=repo, live=sidecar, db_path=db_path, now=_later(hours),
        llm_for=lambda contestant, config: llms[contestant.label], **kw,
    )


def _rechecks(store, bid):
    return [f for f in store.forecasts(bid) if f.kind == "recheck"]


def test_a_price_move_re_asks_every_contestant_once_at_the_same_reading(tmp_path):
    llms = {
        "A": ScriptedLLM(lambda a, p: reply([0.55, 0.45], reasoning="A thinks the launch is on track")),
        "B": ScriptedLLM(hold_everything([0.35, 0.65])),
    }
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms)
    assert all(len(llm.calls) == 3 for llm in llms.values())

    # Nothing moved: a pass asks nobody.
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == []
    # A move under the 10 point trigger: still nobody.
    sidecar.set_prices(addr(1), [0.48, 0.52])
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == []
    assert all(len(llm.calls) == 3 for llm in llms.values())

    sidecar.set_prices(addr(1), [0.52, 0.48])  # 12 points since the opening reading
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == [addr(1)]

    # Every contestant was asked exactly once more, about that market, at one reading.
    assert all(len(llm.calls) == 4 for llm in llms.values())
    again = _rechecks(store, bid)
    assert len(again) == 2 and {f.market_address for f in again} == {addr(1)}
    assert len({f.reading_id for f in again}) == 1
    readings = store.readings(bid)
    assert [r.kind for r in readings] == ["opening", "opening", "opening", "recheck"]
    assert readings[-1].implied_probabilities_json == [0.52, 0.48]

    # The call says what moved and what this contestant said before.
    user = llms["A"].calls[-1][1]
    assert "This is a re-check" in user and "Markets still to come" not in user
    assert 'Market probabilities then: "Yes" 0.400, "No" 0.600' in user
    assert 'Market probabilities now: "Yes" 0.520, "No" 0.480' in user
    assert 'Your estimates then: "Yes" 0.550, "No" 0.450' in user
    assert "Your reasoning then: A thinks the launch is on track" in user
    assert "Look for news that explains the move" in user
    assert 'Your estimates then: "Yes" 0.350, "No" 0.650' in llms["B"].calls[-1][1]
    assert "implied_prob=0.5200" in user  # the market text carries the new price

    # The price has not moved since that reading: the next pass asks nobody.
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1.2)["rechecked"] == []
    assert all(len(llm.calls) == 4 for llm in llms.values())


def test_at_most_two_re_checks_per_market_one_in_each_half(tmp_path):
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms)

    def move_and_poll(yes: float, hours: float) -> list[str]:
        sidecar.set_prices(addr(1), [yes, round(1 - yes, 2)])
        return _poll(db_path, repo, sidecar, bid, llms, hours=hours)["rechecked"]

    assert move_and_poll(0.55, 1) == [addr(1)]    # first half: used
    assert move_and_poll(0.70, 2) == []           # still the first half: waits
    assert move_and_poll(0.70, 6) == [addr(1)]    # second half: asked, at the price of now
    assert move_and_poll(0.30, 7) == []           # two is the most
    assert move_and_poll(0.80, 9) == []
    assert len(_rechecks(store, bid)) == 4        # two re-checks x two contestants
    assert all(len(llm.calls) == 5 for llm in llms.values())
    assert [r.implied_probabilities_json[0] for r in store.readings(bid) if r.kind == "recheck"] == [0.55, 0.70]


def test_the_number_of_re_checks_per_market_is_a_rule_of_the_benchmark(tmp_path):
    def rechecked(folder, most: int) -> list[float]:
        llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
        rules = BenchmarkRules(max_rechecks_per_market=most)
        db_path, repo, store, sidecar, bid = _opened(folder, llms, rules=rules)
        for yes, hours in ((0.55, 1), (0.70, 4), (0.30, 6), (0.80, 8)):
            sidecar.set_prices(addr(1), [yes, round(1 - yes, 2)])
            _poll(db_path, repo, sidecar, bid, llms, hours=hours)
        assert all(len(llm.calls) == 3 + len(_rechecks(store, bid)) // 2 for llm in llms.values())
        return [r.implied_probabilities_json[0] for r in store.readings(bid) if r.kind == "recheck"]

    (tmp_path / "one").mkdir(), (tmp_path / "three").mkdir()
    assert rechecked(tmp_path / "one", 1) == [0.55]
    # Market 1 closes in 10 hours: thirds end at 3h20 and 6h40.
    assert rechecked(tmp_path / "three", 3) == [0.55, 0.70, 0.80]


def test_a_decided_market_and_a_closing_market_are_not_re_checked(tmp_path):
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms)
    sidecar.set_prices(addr(1), [0.96, 0.04])  # decided: nothing left to forecast
    sidecar.set_prices(addr(2), [0.60, 0.40])
    sidecar.set_status(addr(3), "closed")
    sidecar.set_prices(addr(3), [0.90, 0.10])
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == [addr(2)]
    # Market 1 closes in 10 hours: nothing is read for it in its last minutes.
    sidecar.set_prices(addr(1), [0.60, 0.40])
    calls_before = len(sidecar.price_calls)
    assert _poll(db_path, repo, sidecar, bid, llms, hours=9.99, check_results=False)["rechecked"] == []
    assert len(sidecar.price_calls) == calls_before


def test_re_checks_can_be_turned_off(tmp_path):
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms, rules=BenchmarkRules(recheck_points=None))
    sidecar.set_prices(addr(1), [0.80, 0.20])
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == []
    assert all(len(llm.calls) == 3 for llm in llms.values())


def test_a_sell_at_a_re_check_fills_at_the_new_reading_and_is_scored(tmp_path):
    def a(address, prompt):
        if address != addr(1):
            return reply([0.5, 0.5])
        if "This is a re-check" in prompt:  # the price rose to its estimate: take the profit
            return reply([0.60, 0.40], action="sell", market_address=addr(1), outcome_idx=0, size_usdc=1000)
        return reply([0.60, 0.40], action="buy", market_address=addr(1), outcome_idx=0, size_usdc=40)

    llms = {"A": ScriptedLLM(a), "B": ScriptedLLM(hold_everything())}
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms)
    sidecar.set_prices(addr(1), [0.60, 0.40])
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == [addr(1)]

    a_id = next(c.contestant_id for c in store.contestants(bid) if c.label == "A")
    sold = [f for f in store.forecasts(bid, a_id) if f.kind == "recheck"][0]
    assert sold.status == "filled" and sold.action == "sell" and sold.fill_price == 0.60
    assert sold.shares == pytest.approx(100.0)     # everything bought at 0.40 for 40 USDC
    assert sold.fill_usdc == pytest.approx(60.0)   # sold at the re-check's 0.60
    # The re-check showed the position it was deciding about.
    assert "Trading budget left: 110.00 USDC of 150.00" in llms["A"].calls[-1][1]

    for i in (1, 2, 3):
        sidecar.set_winner(addr(i), 1)  # "Yes" lost: selling early was right
    service.record_results(store, store.get_benchmark(bid), sidecar, now=_later(48))
    bench = store.get_benchmark(bid)
    assert bench.status == "final"
    result = service.results(store, bench)
    row = next(r for r in result["standings"] if r["label"] == "A")
    assert row["profit_usdc"] == pytest.approx(20.0) and row["sold_early"] == 1 and row["lost"] == 0
    assert result["markets"][0]["rechecks"] == 1


def test_a_re_check_continues_the_contestants_run_and_its_spend_cap(tmp_path):
    llms = {"A": ScriptedLLM(hold_everything(), cost=0.30), "B": ScriptedLLM(hold_everything(), cost=0.01)}
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms, rules=BenchmarkRules(spend_cap_usd=1.0))
    # A spent 0.90 of its 1.00 in the opening round; one more call would pass the cap.
    sidecar.set_prices(addr(1), [0.55, 0.45])
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == [addr(1)]

    assert len(llms["A"].calls) == 3 and len(llms["B"].calls) == 4
    by_label = {c.label: c for c in store.contestants(bid)}
    assert by_label["A"].status == "capped" and by_label["B"].status == "ok"
    skipped = [f for f in _rechecks(store, bid) if f.contestant_id == by_label["A"].contestant_id]
    assert [f.status for f in skipped] == ["skipped"]
    # A keeps its opening forecast for that market in the results.
    result = service.results(store, store.get_benchmark(bid))
    cell = result["markets"][0]["contestants"][by_label["A"].contestant_id]
    assert cell["probabilities"] == [0.5, 0.5] and cell["calls"] == 2

    # One run per contestant holds the opening round and the re-check, in order.
    with Session(repo.engine) as s:
        runs = s.exec(select(Run)).all()
        steps = s.exec(select(Step).where(Step.run_id == store.contestant_run(by_label["B"].contestant_id)[0])).all()
    assert len(runs) == 2 and {r.status for r in runs} == {"completed"}
    assert [st.step_idx for st in steps] == [0, 1, 2, 3]
    assert steps[-1].observation_json["benchmark"]["kind"] == "recheck"


def test_the_pass_records_results_and_stops_watching_a_final_benchmark(tmp_path):
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms)
    for i in (1, 2, 3):
        sidecar.set_winner(addr(i), 0)
    sidecar.set_prices(addr(2), [0.90, 0.10])
    out = _poll(db_path, repo, sidecar, bid, llms, hours=48)
    assert out == {"rechecked": [], "resolved_now": 3, "status": "final"}
    assert poll_all(repo=repo, live=sidecar, db_path=db_path) == []  # nothing left to watch


def test_a_stopped_benchmark_and_another_network_are_left_alone(tmp_path):
    llms = {"A": ScriptedLLM(hold_everything()), "B": ScriptedLLM(hold_everything())}
    db_path, repo, store, sidecar, bid = _opened(tmp_path, llms)
    sidecar.set_prices(addr(1), [0.60, 0.40])
    sidecar._network = "testnet"  # the sidecar was switched: nobody gets a reading
    assert poll_all(repo=repo, live=sidecar, db_path=db_path, llm_for=lambda c, cfg: llms[c.label]) == []
    sidecar._network = "mainnet"
    store.update_benchmark(bid, status="stopped")
    assert _poll(db_path, repo, sidecar, bid, llms, hours=1)["rechecked"] == []
    assert all(len(llm.calls) == 3 for llm in llms.values())


def test_the_trigger_rules():
    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    close = t0 + timedelta(hours=10)
    rules = BenchmarkRules(recheck_points=0.10)
    base = dict(opened_at=t0, closes_at=close)

    assert moved_by([0.4, 0.6], [0.52, 0.48]) == pytest.approx(0.12)
    assert moved_by([0.2, 0.3, 0.5], [0.2, 0.45, 0.35]) == pytest.approx(0.15)
    assert moved_by([0.4, 0.6], [0.5]) == 0.0

    due = lambda shown, current, times, hours: recheck_due(  # noqa: E731
        rules, shown=shown, current=current, recheck_times=times, now=t0 + timedelta(hours=hours), **base
    )
    assert due([0.4, 0.6], [0.5, 0.5], [], 1)             # exactly the trigger counts
    assert not due([0.4, 0.6], [0.49, 0.51], [], 1)
    assert not due([0.4, 0.6], [0.96, 0.04], [], 1)       # decided
    assert not due([0.4, 0.6], [0.6, 0.4], [t0 + timedelta(hours=1)], 4)   # first half used
    assert due([0.4, 0.6], [0.6, 0.4], [t0 + timedelta(hours=1)], 5)       # second half open
    assert not due([0.4, 0.6], [0.6, 0.4], [t0 + timedelta(hours=6)], 7)   # second half used
    assert not recheck_due(
        BenchmarkRules(recheck_points=None), shown=[0.4, 0.6], current=[0.9, 0.1], recheck_times=[],
        now=t0, **base,
    )
    # Three allowed: one in each third of the 10 hours (0 to 3h20, to 6h40, to the close).
    hour = lambda h: t0 + timedelta(hours=h)  # noqa: E731
    in_thirds = lambda times, at: recheck_due(  # noqa: E731
        BenchmarkRules(recheck_points=0.10, max_rechecks_per_market=3),
        shown=[0.4, 0.6], current=[0.6, 0.4], recheck_times=times, now=hour(at), **base,
    )
    assert not in_thirds([hour(1)], 3)              # first third used
    assert in_thirds([hour(1)], 4)                  # second third open
    assert not in_thirds([hour(1), hour(4)], 6)     # second third used
    assert in_thirds([hour(1), hour(4)], 7)         # last third open
    assert not in_thirds([hour(1), hour(4), hour(7)], 9)
    assert not in_thirds([hour(7)], 9)              # a late first re-check used the last third
    # One allowed: any time before the close, once.
    once = lambda times, at: recheck_due(  # noqa: E731
        BenchmarkRules(recheck_points=0.10, max_rechecks_per_market=1),
        shown=[0.4, 0.6], current=[0.6, 0.4], recheck_times=times, now=hour(at), **base,
    )
    assert once([], 9) and not once([hour(1)], 9)
    # A market that was first re-checked late still has no slot left in that half.
    assert slot_open(recheck_times=[], now=t0 + timedelta(hours=9), **base)
    # Without a close time the whole life counts as one half.
    assert slot_open(opened_at=t0, closes_at=None, recheck_times=[], now=t0)
    assert not slot_open(opened_at=t0, closes_at=None, recheck_times=[t0], now=t0 + timedelta(days=3))
