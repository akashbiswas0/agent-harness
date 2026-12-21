"""Paper-mode end-to-end loop test.

Drives the full observe->think->act->log->finalize loop offline with a mock
sidecar + scripted mock LLM, then proves the trajectory is retrievable. This is
the "loop + logging + retrieval" proof, minus the on-chain broadcast.
"""

from datetime import datetime, timedelta, timezone

import pytest

from harness import runner
from harness.config import load_config
from harness.delphi.mock import MockDelphiClient
from harness.executor import VirtualPortfolio
from harness.llm.mock import MockLLMClient
from harness.scaffolds.single_market_analyst import example_buy_decision
from harness.store.db import make_engine
from harness.store.repository import Repository
from tests.test_config import EXAMPLE

MOCK_MARKET = "0x1111111111111111111111111111111111111111"
OTHER_MARKET = "0x2222222222222222222222222222222222222222"


def _paper_config():
    cfg = load_config(EXAMPLE)
    cfg.model.model_identifier = "test/model"  # avoid env dependency
    cfg.logging.export_jsonl = False
    cfg.scaffold.params["max_steps"] = 4
    return cfg


def _record_buy(repo, cfg, market, *, wallet=None):
    rid = repo.start_run(cfg, "test/model", wallet_address=wallet)
    repo.write_step(
        rid,
        step_idx=0,
        action_type="buy",
        trade={
            "market_address": market,
            "outcome_idx": 0,
            "side": "buy",
            "shares": 1.689,
            "fill_usdc": 1.0,
            "mode": cfg.mode,
            "simulated": cfg.mode == "paper",
            "status": "filled",
        },
    )
    repo.finalize_run(rid, "completed")


def test_live_portfolio_seed_excludes_same_named_paper_other_network_and_wallet():
    """A reused agent name must not make unrelated history appear as a held position."""
    repo = Repository(make_engine(":memory:"))
    cfg = _paper_config()
    cfg.agent.name = "shared-name"
    cfg.network = "mainnet"

    # The false-positive shape from issue 14: same agent name, but a paper experiment.
    _record_buy(repo, cfg, MOCK_MARKET)

    # Same name/mode but another chain and another signer are unrelated books too.
    cfg.mode = "live"
    cfg.network = "testnet"
    _record_buy(repo, cfg, MOCK_MARKET, wallet="0xtarget")
    cfg.network = "mainnet"
    _record_buy(repo, cfg, MOCK_MARKET, wallet="0xother")

    # Only this trade belongs to the current live portfolio.
    _record_buy(repo, cfg, OTHER_MARKET, wallet="0xtarget")
    portfolio = VirtualPortfolio(starting_cash=100.0)
    runner._seed_live_portfolio(repo, cfg, portfolio, wallet_address="0xtarget")

    assert portfolio.position_shares(OTHER_MARKET, 0) == pytest.approx(1.689)
    assert portfolio.position_shares(MOCK_MARKET, 0) == 0


def test_stop_during_llm_think_discards_decision_and_places_no_trade():
    # Stop can arrive while the model is thinking (web search can take minutes).
    # The decision produced by that in-flight call must be discarded — no trade
    # may be placed after the user asked the agent to stop.
    import threading

    cfg = _paper_config()
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    stop = threading.Event()

    def _decide(_system, _user):
        stop.set()  # the user clicks Stop mid-THINK
        return example_buy_decision(MOCK_MARKET, 0, 5.0)

    llm = MockLLMClient(responses=_decide)
    result = runner.run(cfg, client=client, llm=llm, repo=repo, stop_event=stop)

    assert result.status == "stopped"
    assert result.trades == 0
    traj = repo.get_trajectory(result.run_id)
    assert traj["run"]["status"] == "stopped"
    assert traj["trades"] == []


def test_rate_limited_wake_fails_but_is_labelled():
    # A 429 from the LLM must NOT crash the run loop
    from harness.llm.base import LLMRateLimitError

    cfg = _paper_config()
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()

    def _throttle(_system, _user):
        raise LLMRateLimitError("429 Too Many Requests")

    llm = MockLLMClient(responses=_throttle)

    result = runner.run(cfg, client=client, llm=llm, repo=repo)

    assert result.status == "failed"
    assert result.error and "429" in result.error
    assert "rate-limited" in result.error.lower()
    # the failure is persisted on the run, not lost
    traj = repo.get_trajectory(result.run_id)
    assert traj["run"]["status"] == "failed"
    assert "429" in (traj["run"]["error"] or "")


def test_transient_llm_error_after_trades_completes_with_retained_fills():
    # A malformed upstream LLM body must not discard filled trades from earlier steps.
    from harness.llm.base import LLMError

    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 5
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()

    def _responses(_system, _user):
        if not hasattr(_responses, "n"):
            _responses.n = 0
        _responses.n += 1
        if _responses.n == 1:
            return example_buy_decision(MOCK_MARKET, 0, 5.0)
        raise LLMError("OpenRouter returned a non-JSON response body")

    llm = MockLLMClient(responses=_responses)

    result = runner.run(cfg, client=client, llm=llm, repo=repo)

    assert result.status == "completed"
    assert result.trades == 1
    assert result.error is None
    traj = repo.get_trajectory(result.run_id)
    assert traj["run"]["status"] == "completed"
    assert len(traj["trades"]) == 1


def test_paper_run_end_to_end_is_retrievable():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 2  # buy then hold; hold continues but steps cap ends
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    # step 0: buy; step 1: hold (no longer terminates the run by itself).
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            '{"action": "hold", "reasoning": "no more edge"}',
        ]
    )

    result = runner.run(cfg, client=client, llm=llm, repo=repo)

    assert result.status == "completed"
    assert result.mode == "paper"
    assert result.trades == 1
    assert result.final_pnl_usdc is not None

    # retrievable trajectory
    traj = repo.get_trajectory(result.run_id)
    assert traj["run"]["mode"] == "paper"
    assert traj["run"]["wallet_address"] == client.health().wallet_address
    # a buy step + a hold step
    actions = [s["action_type"] for s in traj["steps"]]
    assert "buy" in actions and "hold" in actions
    # the buy was a simulated paper fill: no tx hash, simulated flag set
    assert len(traj["trades"]) == 1
    trade = traj["trades"][0]
    assert trade["side"] == "buy"
    assert trade["mode"] == "paper"
    assert trade["simulated"] is True
    assert trade["tx_hash"] is None
    assert trade["status"] == "filled"
    assert abs(trade["fill_usdc"] - 5.0) < 1e-6  # 12.5 sh * 0.40

    # the step recorded prompt + raw response + usage (training-ready)
    buy_step = next(s for s in traj["steps"] if s["action_type"] == "buy")
    assert buy_step["prompt_json"]["system"]
    assert buy_step["llm_response_raw"]
    assert buy_step["llm_usage_json"]["total_tokens"] == 15


def test_paper_run_writes_equity_snapshots_and_baseline():
    # Each step writes a mark-to-market EquitySnapshot, and the run records the
    # configured starting capital so % return is comparable across agents.
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 2  # buy then hold (hold no longer ends the run)
    cfg.risk.starting_capital_usdc = 10_000.0
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            '{"action": "hold", "reasoning": "done"}',
        ]
    )
    result = runner.run(cfg, client=client, llm=llm, repo=repo)
    assert result.status == "completed"

    traj = repo.get_trajectory(result.run_id)
    assert traj["run"]["starting_capital_usdc"] == 10_000.0

    series = repo.get_equity_series(result.run_id)
    assert len(series) == 2  # one per step (buy, then hold)
    # After spending ~5 USDC on shares marked at spot, portfolio value ~= baseline.
    last = series[-1]
    assert abs(last["cash_usdc"] + last["positions_value_usdc"] - last["portfolio_value_usdc"]) < 1e-6
    assert abs(last["portfolio_value_usdc"] - 10_000.0) < 50.0  # mark-to-market near baseline


def test_paper_run_continues_portfolio_across_wakes():
    # A continuous agent starts a fresh run per wake; the paper portfolio must CARRY
    # OVER (cash + open positions), not reset to the baseline each run (which would saw-tooth
    # the leaderboard line and discard accrued P&L).
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()

    cfg1 = _paper_config()
    cfg1.risk.starting_capital_usdc = 10_000.0
    r1 = runner.run(
        cfg1, client=client, repo=repo,
        llm=MockLLMClient(responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            '{"action": "hold", "reasoning": "done"}',
        ]),
    )
    assert r1.status == "completed" and r1.trades == 1

    # Second wake: same agent + DB, holds immediately. Its first snapshot must reflect the
    # prior cash (~9995 after the ~5 USDC buy) and the carried-over position — not a reset.
    cfg2 = _paper_config()
    cfg2.risk.starting_capital_usdc = 10_000.0
    r2 = runner.run(
        cfg2, client=client, repo=repo,
        llm=MockLLMClient(responses=['{"action": "hold", "reasoning": "holding"}']),
    )
    assert r2.status == "completed" and r2.trades == 0

    snap = repo.get_equity_series(r2.run_id)[0]
    assert abs(snap["cash_usdc"] - 9995.0) < 1e-6   # seeded from prior run, not reset to 10000
    assert snap["positions_value_usdc"] > 0.0       # the run-1 position carried into run 2


def test_paper_run_holds_when_model_holds():
    cfg = _paper_config()
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    llm = MockLLMClient(responses=['{"action":"hold","reasoning":"nothing"}'])
    result = runner.run(cfg, client=client, llm=llm, repo=repo)
    assert result.status == "completed"
    assert result.trades == 0
    traj = repo.get_trajectory(result.run_id)
    assert traj["steps"][0]["action_type"] == "hold"
    assert len(traj["trades"]) == 0


def test_paper_run_respects_max_buys():
    cfg = _paper_config()
    cfg.risk.max_buys = 1
    cfg.risk.max_sells = -1
    cfg.scaffold.params["max_steps"] = 5
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    # try to buy twice; risk should stop after the first
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            example_buy_decision("0x2222222222222222222222222222222222222222", 0, 5.0),
        ]
    )
    result = runner.run(cfg, client=client, llm=llm, repo=repo)
    assert result.trades == 1
    traj = repo.get_trajectory(result.run_id)
    filled = [t for t in traj["trades"] if t["status"] == "filled"]
    assert len(filled) == 1


def test_max_buys_violation_ends_evaluation_instead_of_spamming_rejections():
    cfg = _paper_config()
    cfg.risk.max_buys = 1
    cfg.scaffold.params["max_steps"] = -1
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            example_buy_decision(MOCK_MARKET, 0, 5.0),
        ]
    )

    result = runner.run(cfg, client=client, llm=llm, repo=repo, session_id="sess")
    traj = repo.get_trajectory(result.run_id)
    assert len(traj["steps"]) == 2
    assert traj["steps"][-1]["action_result_json"]["policy_code"] == "max_buys"
    assert sum(t["status"] == "rejected" for t in traj["trades"]) == 1
    assert any("evaluation complete" in note for note in result.notes)


def test_full_market_does_not_end_an_evaluation_that_can_still_trade():
    # A per-market position cap only blocks that market: the agent must still be able
    # to buy elsewhere in the same wake.
    cfg = _paper_config()
    cfg.risk.max_position_per_market_usdc = 5.0
    cfg.risk.max_buys = 3
    cfg.scaffold.params["max_steps"] = 3
    repo = Repository(make_engine(":memory:"))
    result = runner.run(
        cfg,
        client=MockDelphiClient(),
        llm=MockLLMClient(
            responses=[
                example_buy_decision(MOCK_MARKET, 0, 5.0),
                example_buy_decision(MOCK_MARKET, 0, 5.0),
                example_buy_decision(OTHER_MARKET, 0, 5.0),
            ]
        ),
        repo=repo,
    )

    traj = repo.get_trajectory(result.run_id)
    codes = [(s.get("action_result_json") or {}).get("policy_code") for s in traj["steps"]]
    assert codes[1] == "position_full"
    filled = [t["market_address"] for t in traj["trades"] if t["status"] == "filled"]
    assert filled == [MOCK_MARKET, OTHER_MARKET]


def test_exhausted_budget_ends_the_evaluation():
    # Unlike a full market, no remaining USDC blocks every market.
    cfg = _paper_config()
    cfg.risk.starting_capital_usdc = 5.0
    cfg.risk.max_buys = 5
    cfg.scaffold.params["max_steps"] = 4
    repo = Repository(make_engine(":memory:"))
    result = runner.run(
        cfg,
        client=MockDelphiClient(),
        llm=MockLLMClient(
            responses=[
                example_buy_decision(MOCK_MARKET, 0, 5.0),
                example_buy_decision(OTHER_MARKET, 0, 5.0),
                example_buy_decision(OTHER_MARKET, 0, 5.0),
            ]
        ),
        repo=repo,
    )

    traj = repo.get_trajectory(result.run_id)
    assert len(traj["steps"]) == 2
    assert traj["steps"][-1]["action_result_json"]["policy_code"] == "insufficient_funds"
    assert any("evaluation complete" in note for note in result.notes)


def test_repeated_blocked_buys_stop_the_evaluation():
    # An agent that keeps re-proposing a blocked trade burns a model call per step,
    # so consecutive rejections end the wake instead of spinning to max_steps.
    cfg = _paper_config()
    cfg.risk.max_position_per_market_usdc = 5.0
    cfg.risk.max_buys = 10
    cfg.scaffold.params["max_steps"] = 12
    repo = Repository(make_engine(":memory:"))
    result = runner.run(
        cfg,
        client=MockDelphiClient(),
        llm=MockLLMClient(responses=lambda *_: example_buy_decision(MOCK_MARKET, 0, 5.0)),
        repo=repo,
    )

    traj = repo.get_trajectory(result.run_id)
    assert len(traj["steps"]) == 1 + runner.MAX_CONSECUTIVE_REJECTIONS
    rejected = [t for t in traj["trades"] if t["status"] == "rejected"]
    assert len(rejected) == runner.MAX_CONSECUTIVE_REJECTIONS
    assert any("consecutive rejected actions" in note for note in result.notes)


def test_one_shot_run_completes_at_max_buys():
    cfg = _paper_config()
    cfg.risk.max_buys = 1
    cfg.risk.max_sells = -1
    cfg.scaffold.params["max_steps"] = 4
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            '{"action":"hold","reasoning":"x"}',
        ]
    )
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)
    assert result.status == "completed"
    assert len(repo.get_trajectory(result.run_id)["steps"]) == 1
    assert any("one-shot" in n for n in result.notes)


def test_sell_still_allowed_after_max_buys():  # continuous: hold/sell after the cap
    from harness.scaffolds.single_market_analyst import example_sell_decision

    cfg = _paper_config()
    cfg.risk.max_buys = 1
    cfg.risk.max_sells = -1
    cfg.scaffold.params["max_steps"] = 4
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            example_sell_decision(MOCK_MARKET, 0, 50.0),
            '{"action":"hold","reasoning":"flat"}',
        ]
    )
    result = runner.run(cfg, client=client, llm=llm, repo=repo, session_id="sess")
    assert result.trades == 2  # 1 buy + 1 sell
    traj = repo.get_trajectory(result.run_id)
    sides = [t["side"] for t in traj["trades"] if t["status"] == "filled"]
    assert sides == ["buy", "sell"]


def test_a_closed_held_market_is_neither_buyable_nor_actionable():
    cfg = _paper_config()
    market = MockDelphiClient().get_market(MOCK_MARKET).model_copy(
        update={"status": "awaiting_settlement"}
    )
    portfolio = VirtualPortfolio(100.0)
    portfolio.apply_buy(market.id, 0, 10.0, 4.0)
    obs = runner._build_observation(cfg, [market], portfolio, 96.0, None)
    view = obs["markets"][0]
    assert view["buy_allowed"] is False
    assert view["buy_block_reason"] == "market closed"
    assert not runner._has_actionable_market(obs)


def test_a_sell_in_a_closed_market_is_refused_not_filled():
    from harness.scaffolds.single_market_analyst import example_sell_decision

    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 3
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            example_sell_decision(MOCK_MARKET, 0, 50.0),
            '{"action":"hold","reasoning":"wait"}',
        ]
    )
    original_complete = llm.complete

    def close_after_the_buy(*args, **kwargs):
        if len(llm.calls) == 1:  # the buy has filled; trading closes before the sell
            client._markets[MOCK_MARKET].status = "awaiting_settlement"
        return original_complete(*args, **kwargs)

    llm.complete = close_after_the_buy
    result = runner.run(cfg, client=client, llm=llm, repo=repo, session_id="sess")
    sells = [t for t in repo.get_trajectory(result.run_id)["trades"] if t["side"] == "sell"]
    assert [t["status"] for t in sells] == ["rejected"]


def test_full_exit_frees_open_market_slot_for_a_new_entry():
    from harness.scaffolds.single_market_analyst import example_sell_decision

    cfg = _paper_config()
    cfg.risk.max_buys = 3
    cfg.risk.max_open_markets = 1
    cfg.scaffold.params["max_steps"] = 3
    repo = Repository(make_engine(":memory:"))
    result = runner.run(
        cfg,
        client=MockDelphiClient(),
        llm=MockLLMClient(
            responses=[
                example_buy_decision(MOCK_MARKET, 0, 5.0),
                example_sell_decision(MOCK_MARKET, 0, 50.0),
                example_buy_decision(OTHER_MARKET, 0, 5.0),
            ]
        ),
        repo=repo,
    )

    filled = [t for t in repo.get_trajectory(result.run_id)["trades"] if t["status"] == "filled"]
    assert [(t["side"], t["market_address"]) for t in filled] == [
        ("buy", MOCK_MARKET),
        ("sell", MOCK_MARKET),
        ("buy", OTHER_MARKET),
    ]


def test_partial_exit_does_not_free_open_market_slot():
    from harness.scaffolds.single_market_analyst import example_sell_decision

    cfg = _paper_config()
    cfg.risk.max_buys = 3
    cfg.risk.max_open_markets = 1
    cfg.scaffold.params["max_steps"] = 5
    repo = Repository(make_engine(":memory:"))
    result = runner.run(
        cfg,
        client=MockDelphiClient(),
        llm=MockLLMClient(
            responses=[
                example_buy_decision(MOCK_MARKET, 0, 5.0),
                example_sell_decision(MOCK_MARKET, 0, 1.0),
                example_buy_decision(OTHER_MARKET, 0, 5.0),
                example_buy_decision(OTHER_MARKET, 0, 5.0),
            ]
        ),
        repo=repo,
    )

    traj = repo.get_trajectory(result.run_id)
    assert len(traj["steps"]) == 3  # one policy rejection ends this evaluation
    assert traj["steps"][-1]["action_result_json"]["policy_code"] == "max_open_markets"
    assert sum(t["status"] == "rejected" for t in traj["trades"]) == 1


def test_new_evaluation_resets_buy_count_but_reconstructs_open_slots():
    cfg = _paper_config()
    cfg.risk.max_buys = 1
    cfg.risk.max_open_markets = 1
    cfg.scaffold.params["max_steps"] = 1
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()

    first = runner.run(
        cfg,
        client=client,
        llm=MockLLMClient(responses=[example_buy_decision(MOCK_MARKET, 0, 5.0)]),
        repo=repo,
    )
    second = runner.run(
        cfg,
        client=client,
        llm=MockLLMClient(responses=[example_buy_decision(MOCK_MARKET, 0, 5.0)]),
        repo=repo,
    )
    third = runner.run(
        cfg,
        client=client,
        llm=MockLLMClient(responses=[example_buy_decision(OTHER_MARKET, 0, 5.0)]),
        repo=repo,
    )

    assert first.trades == 1
    assert second.trades == 1  # max_buys reset for the new wake/evaluation
    third_step = repo.get_trajectory(third.run_id)["steps"][0]
    assert third_step["action_result_json"]["policy_code"] == "max_open_markets"


def test_sell_without_position_is_rejected():
    # A sell with no holdings must not fall into the buy path or invent shares.
    cfg = _paper_config()
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    llm = MockLLMClient(
        responses=[
            '{"action":"sell","market_address":"%s","outcome_idx":0,"size_usdc":5}'
            % MOCK_MARKET,
            '{"action":"hold","reasoning":"done"}',
        ]
    )
    result = runner.run(cfg, client=client, llm=llm, repo=repo)
    assert result.status == "completed"
    assert result.trades == 0
    traj = repo.get_trajectory(result.run_id)
    sell_step = traj["steps"][0]
    assert sell_step["action_type"] == "sell"
    assert sell_step["action_result_json"]["status"] == "rejected"
    rejected = [t for t in traj["trades"] if t["side"] == "sell"]
    assert len(rejected) == 1
    assert rejected[0]["status"] == "rejected"


def test_buy_then_sell_realizes_exit_pnl():
    from harness.scaffolds.single_market_analyst import example_sell_decision

    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 3
    cfg.risk.max_buys = 5
    cfg.risk.max_sells = -1
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    llm = MockLLMClient(
        responses=[
            example_buy_decision(MOCK_MARKET, 0, 5.0),
            example_sell_decision(MOCK_MARKET, 0, 50.0),  # large notional → full exit
            '{"action":"hold","reasoning":"flat"}',
        ]
    )
    result = runner.run(cfg, client=client, llm=llm, repo=repo)
    assert result.status == "completed"
    assert result.trades == 2
    traj = repo.get_trajectory(result.run_id)
    filled = [t for t in traj["trades"] if t["status"] == "filled"]
    assert len(filled) == 2
    buy, sell = filled[0], filled[1]
    assert buy["side"] == "buy"
    assert sell["side"] == "sell"
    assert sell["market_settled"] is True
    assert sell["payout_usdc"] is not None  # cost basis
    # Proceeds should be less than buy cost due to sell spread on the mock.
    assert sell["fill_usdc"] < buy["fill_usdc"]
    # Portfolio flat after full exit.
    sell_step = next(s for s in traj["steps"] if s["action_type"] == "sell")
    port = (sell_step["observation_json"] or {}).get("portfolio") or {}
    # Observation is pre-action; check post via a follow-up isn't needed —
    # assert the sell filled and shares match the buy.
    assert abs(sell["shares"] - buy["shares"]) < 1e-6


def test_unparseable_then_retry_falls_back_to_hold():
    cfg = _paper_config()
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    # first response garbage, retry also garbage -> hold
    llm = MockLLMClient(responses=["not json", "still not json"])
    result = runner.run(cfg, client=client, llm=llm, repo=repo)
    assert result.status == "completed"
    assert result.trades == 0
    traj = repo.get_trajectory(result.run_id)
    step = traj["steps"][0]
    assert step["action_type"] == "hold"
    params = step["action_params_json"]
    assert params["retried_parse"] is True
    # the discarded first attempt is preserved, and usage sums both calls
    assert params["first_parse_attempt_raw"] == "not json"
    assert step["llm_usage_json"]["total_tokens"] == 30  # 15 per call * 2


def test_retry_after_unparseable_drops_web_search():
    # A reasoning model can spend its whole budget searching + reasoning and return EMPTY
    # content. The corrective retry must NOT web-search again (that repeats the failure and
    # re-bills the searches) — it asks for JSON only, freeing the budget to actually answer.
    cfg = _paper_config()
    cfg.model.web_search = True
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    # Step 0: empty content (the observed failure), then a parseable hold on the no-search retry.
    llm = MockLLMClient(responses=["", '{"action":"hold","reasoning":"ok"}'])
    runner.run(cfg, client=client, llm=llm, repo=repo)
    assert llm.web_search_calls[0] is True   # first attempt searched
    assert llm.web_search_calls[1] is False  # retry dropped web search


def test_run_aborts_on_network_mismatch():
    # The sidecar's reported network must match the config's, in any mode —
    # otherwise trades hit the wrong chain and the run is mislabelled.
    cfg = _paper_config()
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient(network="mainnet")  # sidecar on a different chain
    llm = MockLLMClient(responses=['{"action":"hold","reasoning":"x"}'])
    with pytest.raises(runner.NetworkMismatchError):
        runner.run(cfg, client=client, llm=llm, repo=repo)


def test_closed_market_is_one_rejection_not_a_retry_loop():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 4
    cfg.risk.max_buys = 10
    repo = Repository(make_engine(":memory:"))

    class ClosedOnFetch(MockDelphiClient):
        def get_market(self, market_id, *, with_prices=True):
            m = super().get_market(market_id, with_prices=with_prices)
            return m.model_copy(update={"status": "closed"})

    result = runner.run(
        cfg,
        client=ClosedOnFetch(),
        llm=MockLLMClient(
            responses=[
                example_buy_decision(MOCK_MARKET, 0, 5.0),
                example_buy_decision(MOCK_MARKET, 0, 5.0),
                example_buy_decision(MOCK_MARKET, 0, 5.0),
            ]
        ),
        repo=repo,
    )
    traj = repo.get_trajectory(result.run_id)
    codes = [(s.get("action_result_json") or {}).get("policy_code") for s in traj["steps"]]
    assert codes.count("market_not_open") == 1
    assert sum(t["status"] == "rejected" for t in traj["trades"]) == 1
    assert "this market" in traj["trades"][0]["error"]


def test_session_buy_cap_does_not_reset_across_evaluations():
    cfg = _paper_config()
    cfg.risk.max_buys = 10
    cfg.risk.max_session_buys = 1
    cfg.scaffold.params["max_steps"] = 1
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    session = "sess-fixed"

    first = runner.run(
        cfg,
        client=client,
        llm=MockLLMClient(responses=[example_buy_decision(MOCK_MARKET, 0, 5.0)]),
        repo=repo,
        session_id=session,
        wake_reason="startup",
        cycle_idx=1,
    )
    second = runner.run(
        cfg,
        client=client,
        llm=MockLLMClient(responses=[example_buy_decision(OTHER_MARKET, 0, 5.0)]),
        repo=repo,
        session_id=session,
        wake_reason="timer",
        cycle_idx=2,
    )
    assert first.trades == 1
    assert second.trades == 0
    assert any("max_session_buys" in n for n in second.notes)
    traj = repo.get_trajectory(first.run_id)
    assert traj["run"]["session_id"] == session
    assert traj["run"]["wake_reason"] == "startup"

def test_market_past_close_time_is_not_open():
    from harness.delphi.mock import MockDelphiClient as M

    m = M().get_market(MOCK_MARKET)
    assert runner._market_is_open(m)
    assert not runner._market_is_open(m.model_copy(update={"resolves_at": "2020-01-01T00:00:00Z"}))


def test_closed_buy_message_is_human_readable():
    from harness.delphi.mock import MockDelphiClient as M

    m = M().get_market(MOCK_MARKET).model_copy(update={"resolves_at": "2026-01-02T03:04:00Z"})
    msg = runner._closed_buy_message(m)
    assert msg.startswith("Buy order failed at ")
    assert msg.endswith("this market closed at 2026-01-02 03:04 UTC")
    assert "no longer open" in runner._closed_buy_message(m.model_copy(update={"resolves_at": None}))


def test_agent_sees_its_own_trade_and_reasoning_in_the_next_step_and_wake():
    # #49: a buy's reasoning reaches the next decision, in the same wake and the next one.
    # #50: the held position shows its entry price and the thesis to re-check, and the run
    # reports that it still holds something so the watcher can schedule a review.
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    buy = example_buy_decision(MOCK_MARKET, 0, 5.0)
    llm = MockLLMClient(responses=[buy, '{"action": "hold", "reasoning": "done"}'])
    r1 = runner.run(_paper_config(), client=client, repo=repo, llm=llm)
    assert r1.trades == 1 and r1.holds_positions

    first, second = llm.calls[0][1], llm.calls[1][1]
    assert "Your most recent trades" not in first
    assert "Your most recent trades" in second and "estimated edge above threshold" in second
    assert "your reasoning when you bought: estimated edge above threshold" in second
    assert "avg entry price" in second

    llm2 = MockLLMClient(responses=['{"action": "hold", "reasoning": "holding"}'])
    runner.run(_paper_config(), client=client, repo=repo, llm=llm2)
    assert "your reasoning when you bought: estimated edge above threshold" in llm2.calls[0][1]


def test_unpriced_market_is_not_buyable():
    cfg = _paper_config()
    client = MockDelphiClient()
    markets = client.list_markets()
    markets[0].spot_prices = None
    obs = runner._build_observation(cfg, markets, VirtualPortfolio(100.0), 100.0, None)
    view = obs["markets"][0]
    assert view["buy_allowed"] is False
    assert view["buy_block_reason"] == "no price"
    assert view["resolution_rules"] is None
    assert obs["markets"][1]["buy_allowed"] is True


def test_no_actionable_market_skips_the_model_call():
    cfg = _paper_config()
    cfg.risk.starting_capital_usdc = 0.5  # below the smallest buy, and nothing is held
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(responses=['{"action":"hold","reasoning":"nothing"}'])
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)
    assert result.status == "completed"
    assert llm.calls == []
    assert any("no_actionable_markets" in n for n in result.notes)


def test_run_stops_before_the_first_model_call_when_most_markets_are_unpriced(monkeypatch):
    """#128: a list the SDK mostly cannot price ends the run with the count."""
    monkeypatch.delenv("HARNESS_ALLOW_UNPRICED", raising=False)
    cfg = _paper_config()
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    markets = list(client._markets.values())
    assert len(markets) >= 2
    for m in markets[1:] if len(markets) > 2 else markets:
        m.spot_prices = None
    unpriced = sum(1 for m in markets if not m.spot_prices)
    llm = MockLLMClient()
    result = runner.run(cfg, client=client, llm=llm, repo=repo)

    assert llm.calls == []
    assert result.stop_code == "markets_unpriced"
    reason = repo.get_trajectory(result.run_id)["run"]["stop_reason"]
    assert f"cannot price {unpriced} of {len(markets)} listed markets" in reason


def test_unpriced_markets_are_left_out_of_the_prompt(monkeypatch):
    """#112: with the server opt-out the run goes on, with the priced markets only."""
    monkeypatch.setenv("HARNESS_ALLOW_UNPRICED", "1")
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 1
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    markets = list(client._markets.values())
    for m in markets[1:]:
        m.spot_prices = None
    llm = MockLLMClient()
    result = runner.run(cfg, client=client, llm=llm, repo=repo)

    assert len(llm.calls) == 1
    shown = repo.get_trajectory(result.run_id)["steps"][0]["observation_json"]["markets"]
    assert [m["id"] for m in shown] == [markets[0].id]


def test_priced_held_position_is_actionable_only_while_sells_remain():
    # Buys are capped, so only the sell branch of _has_actionable_market can fire.
    cfg = _paper_config()
    cfg.risk.max_buys = 0
    cfg.risk.max_sells = 1
    markets = MockDelphiClient().list_markets()
    portfolio = VirtualPortfolio(100.0)
    portfolio.apply_buy(markets[0].id, 0, 10.0, 5.0)

    obs = runner._build_observation(cfg, markets, portfolio, 95.0, None)
    assert runner._has_actionable_market(obs)

    obs = runner._build_observation(cfg, markets, portfolio, 95.0, None, sells_done=1)
    assert not runner._has_actionable_market(obs)


HOLD = '{"action":"hold","reasoning":"nothing new"}'


def test_unchanged_observation_after_hold_ends_evaluation_without_model_call():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 10
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(responses=[HOLD] * 10)
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)
    traj = repo.get_trajectory(result.run_id)
    assert [s["action_type"] for s in traj["steps"]] == ["hold"]
    assert traj["run"]["stop_reason"].startswith("stopped: no_new_information")


def test_consecutive_holds_on_changing_observations_end_evaluation(monkeypatch):
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 10
    cfg.scaffold.params["max_consecutive_holds"] = 3
    steps = iter(range(100))
    monkeypatch.setattr(runner, "_observation_fingerprint", lambda obs: str(next(steps)))
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(responses=[HOLD] * 10)
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)
    traj = repo.get_trajectory(result.run_id)
    assert [s["action_type"] for s in traj["steps"]] == ["hold"] * 3
    assert traj["run"]["stop_reason"].startswith("stopped: holds_exhausted")


def test_max_consecutive_holds_is_clamped(monkeypatch):
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 10
    cfg.scaffold.params["max_consecutive_holds"] = 0
    steps = iter(range(100))
    monkeypatch.setattr(runner, "_observation_fingerprint", lambda obs: str(next(steps)))
    repo = Repository(make_engine(":memory:"))
    result = runner.run(cfg, client=MockDelphiClient(), llm=MockLLMClient(responses=[HOLD] * 10), repo=repo)
    assert len(repo.get_trajectory(result.run_id)["steps"]) == 1


def test_buy_outside_max_time_to_close_is_refused():
    # The list shows the market inside the window, but its fresh read before the buy
    # closes a year out: the buy check must refuse it, not trust the list.
    cfg = _paper_config()
    cfg.market_selection.max_hours_to_close = 24
    cfg.scaffold.params["max_steps"] = 1
    repo = Repository(make_engine(":memory:"))
    soon = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    class ListedAsShort(MockDelphiClient):
        def list_markets(self, **kw):
            return [m.model_copy(update={"resolves_at": soon}) for m in super().list_markets(**kw)]

    result = runner.run(
        cfg,
        client=ListedAsShort(),
        llm=MockLLMClient(responses=[example_buy_decision(MOCK_MARKET, 0, 5.0)]),
        repo=repo,
    )
    traj = repo.get_trajectory(result.run_id)
    codes = [(s.get("action_result_json") or {}).get("policy_code") for s in traj["steps"]]
    assert codes == ["max_time_to_close"]
    assert result.trades == 0
