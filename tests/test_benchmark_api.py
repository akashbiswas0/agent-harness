from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from harness.api.app import create_app
from harness.api.routers import benchmark as benchmark_router
from harness.benchmark import service
from harness.benchmark.models import BenchmarkRules
from harness.benchmark.rounds import run_opening_round
from harness.benchmark.service import BenchmarkRequest, ContestantSpec
from harness.benchmark.store import BenchmarkStore
from harness.store.repository import Repository
from tests.benchmark_helpers import (
    ScriptedLLM,
    Sidecar,
    addr,
    hold_everything,
    make_benchmark,
    market,
    reply,
)

"""The benchmark endpoints end to end (mock sidecar, scripted models), and the pieces
behind them: the cost estimate, recording results, and the results page."""

MARKETS = [market(i, hours=10 + i, category="crypto" if i % 2 else "sports") for i in range(1, 8)]


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    sidecar = Sidecar(MARKETS)
    sidecar.close = lambda: None  # the endpoints close their client; this one is shared
    llms: dict[str, ScriptedLLM] = {}

    def llm_for(contestant, config):
        return llms.setdefault(contestant.label, ScriptedLLM(hold_everything([0.55, 0.45])))

    monkeypatch.setattr("harness.api.sidecar.is_healthy", lambda _base_url: True)
    monkeypatch.setattr(benchmark_router, "_live_client", lambda settings: sidecar)
    monkeypatch.setattr(benchmark_router, "_llm_for", llm_for)
    db = str(tmp_path / "batch.db")
    app = create_app(
        db_path=db, configs_dir=str(tmp_path / "ui"), sidecar_base_url="http://127.0.0.1:59999",
        dist_dir=None, enable_settle_loop=False,
    )
    return TestClient(app), sidecar, llms, db


def _wait(benchmark_id: str) -> None:
    thread = benchmark_router._THREADS[benchmark_id]
    thread.join(timeout=30)
    assert not thread.is_alive()


def _snapshot(client, **body) -> dict:
    r = client.post("/api/benchmarks/snapshots", json={"count": 5, "choose_by": "closes_soon", **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_options_describe_the_setup_form(ctx):
    client, *_ = ctx
    options = client.get("/api/benchmarks/options").json()
    assert options["contestants"] == {"min": 1, "max": 6}
    assert options["market_count"] == {"min": 5, "max": 100, "default": 20}
    assert options["rules"]["min_edge"]["default"] == 0.05
    assert options["rules"]["max_position_usdc"]["default"] == 50.0
    assert options["money"]["choices"] == ["paper"]
    assert options["rules"]["max_searches_per_call"] == {"min": 1, "max": 5, "default": 5}
    assert options["rules"]["max_rechecks_per_market"] == {"min": 1, "max": 3, "default": 2}
    assert {"value": "sports", "label": "Sports"} in options["categories"]


def test_generate_a_snapshot_then_remove_a_market(ctx):
    client, *_ = ctx
    snap = _snapshot(client, count=5)
    assert snap["network"] == "mainnet" and snap["market_count"] == 5 and not snap["locked"]
    assert [m["market_address"] for m in snap["markets"]] == [addr(i) for i in range(1, 6)]
    assert snap["markets"][0]["implied_probabilities"] == [0.4, 0.6]
    assert "note" not in snap

    fewer = _snapshot(client, count=40)
    assert fewer["market_count"] == 7
    assert fewer["note"] == "7 markets match these filters; you asked for 40."

    sid = snap["snapshot_id"]
    r = client.delete(f"/api/benchmarks/snapshots/{sid}/markets/{addr(2)}")
    assert r.status_code == 200 and r.json()["market_count"] == 4
    assert client.delete(f"/api/benchmarks/snapshots/{sid}/markets/{addr(2)}").status_code == 404
    assert client.get(f"/api/benchmarks/snapshots/{sid}").json()["market_count"] == 4
    assert {s["snapshot_id"] for s in client.get("/api/benchmarks/snapshots").json()} == {
        sid, fewer["snapshot_id"],
    }
    assert client.get("/api/benchmarks/snapshots/nope").status_code == 404


def test_a_snapshot_with_no_matches_is_a_clear_error(ctx):
    client, *_ = ctx
    r = client.post("/api/benchmarks/snapshots", json={"count": 5, "categories": ["weather"]})
    assert r.status_code == 422 and "no markets to choose from" in r.json()["detail"]
    r = client.post("/api/benchmarks/snapshots", json={"count": 3})
    assert r.status_code == 422  # fewer than five markets is not a benchmark


def test_start_a_benchmark_and_read_its_results(ctx):
    client, sidecar, llms, db = ctx
    sid = _snapshot(client)["snapshot_id"]

    def a(address, prompt):
        if address == addr(1):
            return reply([0.70, 0.30], action="buy", market_address=addr(1), outcome_idx=0, size_usdc=20)
        return reply([0.55, 0.45])

    llms["Alpha"] = ScriptedLLM(a)
    r = client.post(
        "/api/benchmarks",
        json={
            "snapshot_id": sid,
            "contestants": [
                {"label": "Alpha", "model_identifier": "lab/model-a", "archetype": "default"},
                {"model_identifier": "lab/model-b", "archetype": "default"},
            ],
        },
    )
    assert r.status_code == 200, r.text
    started = r.json()
    bid = started["benchmark_id"]
    assert started["name"] == "Alpha vs model-b" and started["money"] == "paper"
    assert started["budget_usdc"] == 250.0  # 5 markets x the 50 USDC largest position
    assert [c["label"] for c in started["contestants"]] == ["Alpha", "model-b"]
    _wait(bid)

    got = client.get(f"/api/benchmarks/{bid}").json()
    assert got["status"] == "watching" and got["markets_total"] == 5 and got["markets_resolved"] == 0
    assert got["held_constant"] == {
        "temperature": 0.2, "max_tokens": 16000, "max_rechecks_per_market": 2,
        "memory": False, "one_price_record": True,
    }
    # Each contestant links to its own run page from the standings.
    run_ids = [c["run_id"] for c in got["contestants"]]
    assert all(run_ids) and len(set(run_ids)) == 2
    assert client.get(f"/api/runs/{run_ids[0]}").json()["run"]["session_id"] == got["contestants"][0]["contestant_id"]
    results = got["results"]
    assert results["verdict"]["kind"] == "waiting"
    assert [row["label"] for row in results["standings"]] == ["Alpha", "model-b", "Market price"]
    alpha = results["standings"][0]
    assert alpha["markets_traded"] == 1 and alpha["still_open"] == 1 and alpha["model_calls"] == 5
    assert alpha["open_stake_usdc"] == pytest.approx(20.0)
    first = results["markets"][0]
    assert first["category"] == "crypto" and first["market_url"].endswith("/1")
    cell = first["contestants"][started["contestants"][0]["contestant_id"]]
    assert cell["probabilities"] == [0.7, 0.3] and cell["result"] == "open"
    assert len(results["limits"]) == 4

    # One market's story: the readings, and each contestant's answers with reasoning.
    detail = client.get(f"/api/benchmarks/{bid}/markets/{addr(1)}").json()
    assert [r["kind"] for r in detail["readings"]] == ["opening"]
    assert [c["label"] for c in detail["contestants"]] == ["Alpha", "model-b"]
    answer = detail["contestants"][0]["answers"][0]
    assert answer["status"] == "filled" and answer["reasoning"] == "because"
    assert answer["fill_price"] == 0.4 and answer["probabilities"] == [0.7, 0.3]
    assert client.get(f"/api/benchmarks/{bid}/markets/{addr(99)}").status_code == 404

    # Contestants are shown on the benchmark's page, not among Trade's agents. Their
    # full record is still one click away.
    assert client.get("/api/runs").json() == []
    assert client.get("/api/configs").json() == []
    assert client.get(f"/api/runs/{answer['run_id']}").status_code == 200

    # The snapshot is fixed from the moment a benchmark starts on it.
    assert client.delete(f"/api/benchmarks/snapshots/{sid}/markets/{addr(3)}").status_code == 409
    assert [b["benchmark_id"] for b in client.get("/api/benchmarks").json()] == [bid]

    # Results arrive: every market closes and resolves Yes.
    for i in range(1, 6):
        sidecar.set_winner(addr(i), 0)
    repo = Repository.from_sqlite(db)
    store = BenchmarkStore(repo.engine)
    counts = service.record_results(
        store, store.get_benchmark(bid), sidecar, now=datetime.now(timezone.utc) + timedelta(days=3)
    )
    repo.engine.dispose()
    assert counts == {"checked": 5, "resolved_now": 5, "resolved": 5, "errors": 0}

    final = client.get(f"/api/benchmarks/{bid}").json()
    assert final["status"] == "final" and final["markets_resolved"] == 5
    alpha = next(r for r in final["results"]["standings"] if r["label"] == "Alpha")
    # 50 shares bought for 20 USDC pay 50: a profit of 30 on a 250 budget.
    assert alpha["profit_usdc"] == pytest.approx(30.0) and alpha["return_pct"] == pytest.approx(12.0)
    assert alpha["won"] == 1 and final["results"]["verdict"]["kind"] in ("ahead", "too_close")


def test_results_are_not_asked_for_while_a_market_is_still_trading(ctx):
    client, sidecar, llms, db = ctx
    sid = _snapshot(client)["snapshot_id"]
    bid = client.post(
        "/api/benchmarks",
        json={"snapshot_id": sid, "contestants": [{"model_identifier": "lab/model-a"}]},
    ).json()["benchmark_id"]
    _wait(bid)
    sidecar.set_winner(addr(1), 1)
    checked = client.post(f"/api/benchmarks/{bid}/results/check").json()
    assert checked["checked"] == 0 and checked["benchmark"]["status"] == "watching"


def test_one_contestant_is_allowed_and_seven_are_not(ctx):
    client, *_ = ctx
    sid = _snapshot(client)["snapshot_id"]
    one = {"model_identifier": "lab/model-a"}
    assert client.post("/api/benchmarks", json={"snapshot_id": sid, "contestants": [one]}).status_code == 200
    assert client.post("/api/benchmarks", json={"snapshot_id": sid, "contestants": [one] * 7}).status_code == 422
    assert client.post("/api/benchmarks", json={"snapshot_id": sid, "contestants": []}).status_code == 422


def test_requests_that_cannot_run_are_refused_with_the_reason(ctx):
    client, *_ = ctx
    sid = _snapshot(client)["snapshot_id"]
    one = [{"model_identifier": "lab/model-a"}]

    def refused(**body) -> str:
        r = client.post("/api/benchmarks", json={"snapshot_id": sid, "contestants": one, **body})
        assert r.status_code == 422, r.text
        return str(r.json()["detail"])

    assert "not built yet" in refused(money="live")
    assert "unknown strategy 'nope'" in refused(contestants=[{"model_identifier": "m", "archetype": "nope"}])
    assert "snapshot not found" in refused(snapshot_id="missing")
    assert "recheck" in refused(rules={"recheck_points": 0.15})
    assert "max_searches_per_call" in refused(rules={"max_searches_per_call": 6})
    assert "max_rechecks_per_market" in refused(rules={"max_rechecks_per_market": 0})
    assert "server limit" in refused(rules={"spend_cap_usd": 100000})
    assert client.get("/api/benchmarks").json() == []  # nothing was created


def test_a_large_possible_spend_needs_confirmation(ctx):
    client, *_ = ctx
    sid = _snapshot(client)["snapshot_id"]
    body = {
        "snapshot_id": sid,
        "contestants": [{"model_identifier": f"lab/model-{i}"} for i in range(6)],
        "rules": {"spend_cap_usd": 10.0},
    }
    estimate = client.post(
        "/api/benchmarks/estimate",
        json={"snapshot_id": sid, "contestants": body["contestants"], "rules": body["rules"]},
    ).json()
    # No price known and no recorded calls: the 0.25 placeholder, 5 markets, up to 3 calls
    # a market, 6 contestants.
    assert estimate["opening_usd"] == pytest.approx(7.5) and estimate["ceiling_usd"] == pytest.approx(22.5)
    assert estimate["needs_confirmation"] is False and estimate["hard_limit_usd"] == 60.0
    assert estimate["warnings"] == []

    forty = client.post(
        "/api/benchmarks/estimate",
        json={"market_count": 40, "contestants": body["contestants"], "rules": body["rules"]},
    ).json()
    # The first round fits the cap exactly; the re-checks would not, so it stops at the cap.
    assert forty["ceiling_usd"] == 60.0 and forty["needs_confirmation"] is True
    assert forty["contestants"][0]["capped"] and forty["warnings"] == []


PRICES = {
    # USD per token and per search, the way OpenRouter lists them.
    "lab/cheap": {"prompt": 0.000001, "completion": 0.000005, "web_search": 0.01},
    "lab/dear": {"prompt": 0.000004, "completion": 0.00002, "web_search": 0.01},
}


def test_the_estimate_prices_each_model_at_its_own_rate(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS[:5])
    spec = [
        ContestantSpec(label="Cheap", model_identifier="lab/cheap"),
        ContestantSpec(label="Dear", model_identifier="lab/dear"),
        ContestantSpec(label="Unlisted", model_identifier="lab/unlisted"),
    ]
    est = service.estimate(store, BenchmarkRules(), 20, spec, prices=PRICES)
    cheap, dear, unlisted = est["contestants"]
    # 36,700 tokens in, 1,500 out and 2.7 searches a call.
    assert cheap["per_call_usd"] == pytest.approx(0.0367 + 0.0075 + 0.027)
    assert dear["per_call_usd"] == pytest.approx(0.1468 + 0.03 + 0.027)
    assert cheap["source"] == dear["source"] == "priced" and "OpenRouter's price" in cheap["basis"]
    assert cheap["opening_usd"] == pytest.approx(1.42, abs=0.01)
    assert dear["opening_usd"] == pytest.approx(4.08, abs=0.01)
    assert dear["ceiling_usd"] == 5.0 and dear["capped"]  # stops at the spend cap
    assert unlisted["source"] == "placeholder" and unlisted["per_call_usd"] == 0.25
    assert est["hard_limit_usd"] == 15.0 and est["spend_cap_usd"] == 5.0
    assert est["warnings"] == []

    # Web search is most of the cost of a call.
    no_search = service.estimate(store, BenchmarkRules(web_search=False), 20, spec[:1], prices=PRICES)
    assert no_search["contestants"][0]["per_call_usd"] == pytest.approx(0.0017 + 0.0075)
    assert "without web search" in no_search["contestants"][0]["basis"]

    # A lower search limit means fewer searches and less search text to pay for.
    one = service.estimate(store, BenchmarkRules(max_searches_per_call=1), 20, spec[:1], prices=PRICES)
    tokens_in = 1_700 + 35_000 / 2.7
    assert one["contestants"][0]["per_call_usd"] == pytest.approx(tokens_in * 0.000001 + 0.0075 + 0.01, abs=0.0001)
    assert "1 search)" in one["contestants"][0]["basis"]
    # More re-checks per market raise the most it can cost, not the first round.
    three = service.estimate(
        store, BenchmarkRules(max_rechecks_per_market=3, spend_cap_usd=50), 20, spec[:1], prices=PRICES
    )
    assert three["calls_per_market"] == 4 and three["max_rechecks_per_market"] == 3
    assert three["contestants"][0]["ceiling_usd"] == pytest.approx(4 * three["contestants"][0]["opening_usd"], abs=0.05)
    assert service.estimate(store, BenchmarkRules(recheck_points=None), 20, spec[:1], prices=PRICES)["calls_per_market"] == 1
    repo.engine.dispose()


def test_the_results_name_a_contestant_whose_provider_ignored_the_search_limit(tmp_path):
    rules = BenchmarkRules(max_searches_per_call=2)
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS[:5], rules=rules)
    llms = {"A": ScriptedLLM(hold_everything(), searches=2), "B": ScriptedLLM(hold_everything(), searches=4)}
    run_opening_round(bid, repo=repo, live=sidecar, db_path=db_path, llm_for=lambda c, cfg: llms[c.label])
    bench = store.get_benchmark(bid)
    assert service.calls_over_search_limit(store, store.contestants(bid), 2) == {"B": 5}
    note = service.results(store, bench)["limits"][1]
    assert "limit of 2 searches per call was not kept by every provider: B in 5 calls made more" in note
    # Within the limit, or with no limit at all, the note is the plain one.
    plain = "With web search on, models do not all search the same way."
    assert service._search_note(store, BenchmarkRules(max_searches_per_call=4), store.contestants(bid)) == plain
    assert service._search_note(store, BenchmarkRules(max_searches_per_call=None), store.contestants(bid)) == plain
    assert "off" in service._search_note(store, BenchmarkRules(web_search=False), store.contestants(bid))
    repo.engine.dispose()


def test_the_estimate_warns_when_the_first_round_does_not_fit_the_spend_cap(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS[:5])
    spec = [
        ContestantSpec(label="Cheap", model_identifier="lab/cheap"),
        ContestantSpec(label="Dear", model_identifier="lab/dear"),
    ]
    est = service.estimate(store, BenchmarkRules(), 60, spec, prices=PRICES)
    assert len(est["warnings"]) == 1
    warning = est["warnings"][0]
    # 60 calls at about $0.204 is $12.23; $5.00 pays for 24 of them.
    assert warning.startswith("Dear: the first round alone is estimated at $12.23")
    assert "after about 24 of the 60 markets" in warning
    assert est["contestants"][1]["opening_usd"] == 5.0
    repo.engine.dispose()


def test_the_estimate_endpoint_reads_the_price_list(ctx, monkeypatch):
    client, *_ = ctx
    from harness.llm import openrouter_client

    monkeypatch.setattr(openrouter_client, "list_openrouter_prices", lambda **kw: PRICES)
    est = client.post(
        "/api/benchmarks/estimate",
        json={"market_count": 10, "contestants": [{"model_identifier": "lab/cheap"}]},
    ).json()
    assert est["contestants"][0]["source"] == "priced"
    assert est["opening_usd"] == pytest.approx(0.71, abs=0.01)


def test_starting_above_the_confirmation_threshold_needs_spend_ack(ctx, monkeypatch):
    client, *_ = ctx
    monkeypatch.setattr(service, "SPEND_ACK_THRESHOLD_USD", 1.0)
    sid = _snapshot(client)["snapshot_id"]
    body = {"snapshot_id": sid, "contestants": [{"model_identifier": "lab/model-a"}]}
    r = client.post("/api/benchmarks", json=body)
    assert r.status_code == 422 and "spend_ack" in r.json()["detail"]
    assert client.get("/api/benchmarks").json() == []
    r = client.post("/api/benchmarks", json={**body, "spend_ack": True})
    assert r.status_code == 200
    _wait(r.json()["benchmark_id"])


def test_the_estimate_uses_recorded_benchmark_calls_once_there_are_some(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS[:5])
    spec = [ContestantSpec(label="A", model_identifier="lab/model-a")]
    before = service.estimate(store, BenchmarkRules(), 20, spec)
    assert before["contestants"][0]["per_call_usd"] == 0.25
    assert before["contestants"][0]["source"] == "placeholder"

    run_opening_round(
        bid, repo=repo, live=sidecar, db_path=db_path,
        llm_for=lambda contestant, config: ScriptedLLM(hold_everything(), cost=0.04),
    )
    after = service.estimate(store, BenchmarkRules(recheck_points=None), 20, spec)
    row = after["contestants"][0]
    assert row["per_call_usd"] == pytest.approx(0.04) and row["source"] == "measured"
    assert after["calls_per_market"] == 1 and after["opening_usd"] == after["ceiling_usd"] == pytest.approx(0.8)
    repo.engine.dispose()


def test_recorded_calls_count_only_where_they_kept_to_the_search_limit(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS[:5])
    llms = {"A": ScriptedLLM(hold_everything(), cost=0.09, searches=3), "B": ScriptedLLM(hold_everything(), cost=0.02)}
    run_opening_round(bid, repo=repo, live=sidecar, db_path=db_path, llm_for=lambda c, cfg: llms[c.label])
    prices = {"lab/model-a": PRICES["lab/cheap"], "lab/model-b": PRICES["lab/cheap"]}

    def rows(rules):
        spec = [ContestantSpec(label="A", model_identifier="lab/model-a"), ContestantSpec(label="B", model_identifier="lab/model-b")]
        return service.estimate(store, rules, 20, spec, prices=prices)["contestants"]

    # A searched three times in every call, B never did.
    a, b = rows(BenchmarkRules(max_searches_per_call=3))
    assert (a["source"], a["per_call_usd"]) == ("measured", 0.09) and "at most 3 web searches" in a["basis"]
    assert (b["source"], b["per_call_usd"]) == ("measured", 0.02)
    # Under a limit of one search, A's calls say nothing: its list price is used instead.
    a, b = rows(BenchmarkRules(max_searches_per_call=1))
    assert a["source"] == "priced" and "1 search)" in a["basis"]
    assert b["source"] == "measured" and "at most 1 web search" in b["basis"]
    a, b = rows(BenchmarkRules(web_search=False))
    assert a["source"] == "priced" and "without web search" in a["basis"]
    assert b["source"] == "measured" and "made no web search" in b["basis"]
    repo.engine.dispose()


def test_the_same_model_twice_gets_two_labels():
    req = BenchmarkRequest(
        snapshot_id="s",
        contestants=[ContestantSpec(model_identifier="lab/model-a"), ContestantSpec(model_identifier="lab/model-a")],
    )
    assert [c.label for c in req.contestants] == ["model-a", "model-a (2)"]


def test_stop_ends_a_benchmark_that_is_waiting_for_results(ctx):
    client, *_ = ctx
    sid = _snapshot(client)["snapshot_id"]
    bid = client.post(
        "/api/benchmarks", json={"snapshot_id": sid, "contestants": [{"model_identifier": "lab/model-a"}]}
    ).json()["benchmark_id"]
    _wait(bid)
    stopped = client.post(f"/api/benchmarks/{bid}/stop").json()
    assert stopped["status"] == "stopped" and stopped["ended_at"] is not None
    assert client.post("/api/benchmarks/nope/stop").status_code == 404


def test_an_opening_round_cut_off_by_a_restart_is_marked_failed(tmp_path):
    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS[:5])
    store.update_benchmark(bid, status="opening")
    repo.engine.dispose()
    assert benchmark_router.fail_interrupted(db_path) == 1
    repo = Repository.from_sqlite(db_path)
    bench = BenchmarkStore(repo.engine).get_benchmark(bid)
    assert bench.status == "failed" and "interrupted" in bench.error
    repo.engine.dispose()


def test_the_sidecar_must_be_up_to_generate_or_start(tmp_path):
    app = create_app(
        db_path=str(tmp_path / "batch.db"), configs_dir=str(tmp_path / "ui"),
        sidecar_base_url="http://127.0.0.1:59999", dist_dir=None, enable_settle_loop=False,
    )
    client = TestClient(app)
    r = client.post("/api/benchmarks/snapshots", json={"count": 5})
    assert r.status_code == 409 and r.headers["X-Error-Code"] == "sidecar_down"


def _benchmark_mid_opening_round(tmp_path):
    """A benchmark whose opening round is under way: its contestants' runs are `running`."""
    from harness.benchmark.rounds import build_states

    db_path, repo, store, sidecar, bid = make_benchmark(tmp_path, MARKETS[:5])
    store.update_benchmark(bid, status="opening")
    states = build_states(
        store.get_benchmark(bid), repo=repo, store=store,
        market_ids=[r.market_address for r in store.snapshot_markets(store.get_benchmark(bid).snapshot_id)],
        db_path=db_path, llm_for=lambda c, cfg: ScriptedLLM(hold_everything()),
    )
    return db_path, repo, bid, [s.run_id for s in states]


def test_trade_live_controls_leave_a_running_benchmark_alone(tmp_path):
    # Start the app first: at startup it fails any opening round an earlier process left.
    client = TestClient(create_app(
        db_path=str(tmp_path / "bench.db"), configs_dir=str(tmp_path / "ui"),
        sidecar_base_url="http://127.0.0.1:59999", dist_dir=None, enable_settle_loop=False,
    ))
    db_path, repo, _bid, run_ids = _benchmark_mid_opening_round(tmp_path)
    assert db_path == str(tmp_path / "bench.db")
    assert client.get("/api/live/runs").json() == []
    r = client.post(f"/api/runs/{run_ids[0]}/stop")
    assert r.status_code == 409 and "benchmark" in r.json()["detail"]
    client.post("/api/jobs/stop-all")
    assert {repo.get_run_status(rid) for rid in run_ids} == {"running"}
    repo.engine.dispose()


def test_a_restart_ends_the_runs_of_an_interrupted_opening_round(tmp_path):
    db_path, repo, _bid, run_ids = _benchmark_mid_opening_round(tmp_path)
    repo.engine.dispose()
    assert benchmark_router.fail_interrupted(db_path) == 1
    repo = Repository.from_sqlite(db_path)
    assert {repo.get_run_status(rid) for rid in run_ids} == {"failed"}
    repo.engine.dispose()
