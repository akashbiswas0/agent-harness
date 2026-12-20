"""Post-mortem cost protection (#98): session deadline and idle wakes (#113), web search
limits and research reuse (#105), prompt caching (#106), launch estimate (#108), and the
bounds / spend endpoints (#107, #109)."""

import pytest

from harness import runner, watcher
from harness.config import load_config
from harness.delphi.client import DelphiError
from harness.delphi.mock import MockDelphiClient
from harness.estimate import SPEND_ACK_THRESHOLD_USD, estimate_cost
from harness.llm.mock import MockLLMClient
from harness.llm.openrouter_client import _messages
from harness.runner import RunResult
from harness.scaffolds.base import Prompt, render_market_lines, render_market_reference
from harness.store.db import make_engine
from harness.store.repository import Repository
from tests.test_runner_paper import _paper_config
from tests.test_watcher import Clock, Sleeper, StopWatch

EXAMPLE = "configs/example.testnet.yaml"
HOLD = '{"action": "hold", "reasoning": "no edge"}'


@pytest.fixture
def repeat_holds(monkeypatch):
    """Let an evaluation keep asking after a hold, so a test can count its model calls."""
    calls = iter(range(10**6))
    monkeypatch.setattr(runner, "_observation_fingerprint", lambda obs: str(next(calls)))
    monkeypatch.setattr(runner, "DEFAULT_MAX_CONSECUTIVE_HOLDS", 5)


# ---------------------------------------------------------------- #113 session deadline
def test_evaluation_stops_at_the_session_deadline_with_a_slow_model(repeat_holds):
    """#113 done-when: a 60-second limit and a slow model stop inside the evaluation."""
    clock = Clock()

    def slow(_system, _user):
        clock.t += 25  # every model call takes 25 seconds
        return HOLD

    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 10
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(responses=slow)

    result = runner.run(
        cfg, client=MockDelphiClient(), llm=llm, repo=repo, deadline=60.0, monotonic=clock
    )

    assert len(llm.calls) == 3  # calls start at 0s, 25s, 50s; at 75s the limit has passed
    assert result.stop_code == "session_runtime_reached"
    assert "session_runtime_reached" in repo.get_trajectory(result.run_id)["run"]["stop_reason"]


def _watch_cfg(**watch):
    cfg = load_config(EXAMPLE)
    cfg.watch.min_wake_interval_seconds = 0
    for k, v in watch.items():
        setattr(cfg.watch, k, v)
    return cfg


def _run_fn(records, results):
    """A fake evaluation: records its keyword arguments and returns the next scripted result."""

    def run_fn(config, **kw):
        records.append(kw)
        code, trades = results[min(len(records), len(results)) - 1]
        return RunResult(f"run-{len(records)}", "completed", config.mode, trades, None, stop_code=code)

    return run_fn


def _watch(cfg, records, results, *, advance, stop_after=20, **kw):
    clock = Clock()
    sleeper = Sleeper(clock, advance=advance, stop_after=stop_after)
    stops = []
    try:
        watcher.watch(
            cfg, client=MockDelphiClient(), llm=object(), repo=object(),
            run_fn=_run_fn(records, results), sleep=sleeper, monotonic=clock,
            on_session_stop=stops.append, **kw,
        )
    except StopWatch:
        pass
    return stops


def _flaky_snapshot(monkeypatch, fail_on_call):
    """Make the watcher's market-list read hit a sidecar blip on one call."""
    real = watcher._snapshot_selected
    calls = {"n": 0}

    def snapshot(config, client):
        calls["n"] += 1
        if calls["n"] == fail_on_call:
            raise DelphiError("transport_error", "sidecar restarting")
        return real(config, client)

    monkeypatch.setattr(watcher, "_snapshot_selected", snapshot)


def test_a_transient_error_in_the_idle_check_keeps_the_watcher_running(monkeypatch):
    """Read 3 is the idle check at the next timer wake (1 is the startup baseline)."""
    cfg = _watch_cfg(timer_seconds=10, max_cycles=10, position_review_seconds=None)
    _flaky_snapshot(monkeypatch, fail_on_call=3)
    records = []
    _watch(cfg, records, [("no_actionable_markets", 0)], advance=11, stop_after=4)
    assert len(records) == 1


def test_a_transient_error_after_an_evaluation_keeps_the_wake_interval(monkeypatch):
    cfg = _watch_cfg(timer_seconds=100, min_wake_interval_seconds=1000, max_cycles=3)
    _flaky_snapshot(monkeypatch, fail_on_call=3)
    clock = Clock()
    started = []

    def run_fn(config, **_kw):
        started.append(clock())
        return RunResult(f"run-{len(started)}", "completed", config.mode, 1, None)

    watcher.watch(
        cfg, client=MockDelphiClient(), llm=object(), repo=object(), run_fn=run_fn,
        sleep=Sleeper(clock, advance=60), monotonic=clock,
    )
    assert started[2] - started[1] >= 1000


def test_watcher_passes_the_session_deadline_into_each_evaluation():
    cfg = _watch_cfg(max_runtime_seconds=3600, max_cycles=1)
    records = []
    _watch(cfg, records, [(None, 1)], advance=1)
    assert records[0]["deadline"] == 3600.0 and callable(records[0]["monotonic"])


@pytest.mark.parametrize(
    "code", ["spend_cap_run", "spend_cap_session", "spend_cap_day", "session_runtime_reached", "markets_unpriced"]
)
def test_a_cap_reached_in_an_evaluation_ends_the_session(code):
    cfg = _watch_cfg(timer_seconds=10, max_cycles=10)
    records = []
    stops = _watch(cfg, records, [(code, 0)], advance=11)
    assert len(records) == 1  # no further evaluation, although the timer kept firing
    assert stops and code in stops[0]


def test_timer_wakes_are_skipped_after_an_evaluation_with_nothing_to_do():
    """#113 done-when: no timer wake after an evaluation that ended with nothing actionable."""
    cfg = _watch_cfg(timer_seconds=10, max_cycles=10, position_review_seconds=None)
    records = []
    _watch(cfg, records, [("no_actionable_markets", 0)], advance=11, stop_after=8)
    assert len(records) == 1  # eight timer periods passed; none woke the model


def test_a_manual_wake_still_runs_after_an_idle_evaluation():
    import threading

    cfg = _watch_cfg(timer_seconds=10_000, max_cycles=10, position_review_seconds=None)
    records = []
    wake = threading.Event()
    wake.set()
    _watch(cfg, records, [("no_actionable_markets", 0)], advance=1, stop_after=3, wake_event=wake)
    assert [r["wake_reason"] for r in records] == ["startup", "manual"]


def test_session_stops_after_evaluations_in_a_row_without_a_trade():
    cfg = _watch_cfg(timer_seconds=10, max_cycles=10, max_idle_evaluations=3, position_review_seconds=None)
    records = []
    stops = _watch(cfg, records, [(None, 0)], advance=11)
    assert len(records) == 3
    assert stops == ["stopped: idle_session (3 evaluations in a row without a trade)"]


def test_a_trade_resets_the_idle_count():
    cfg = _watch_cfg(timer_seconds=10, max_cycles=5, max_idle_evaluations=3, position_review_seconds=None)
    records = []
    _watch(cfg, records, [(None, 0), (None, 0), (None, 1), (None, 0), (None, 0)], advance=11)
    assert len(records) == 5  # never three in a row without a trade


# ---------------------------------------------------------------- #105 web search
SEARCHED = {"cost": 0.01, "server_tool_use_details": {"web_search_requests": 4}}


def test_search_is_turned_off_after_a_call_that_searched_more_than_allowed(repeat_holds):
    cfg = _paper_config()
    cfg.model.web_search = True
    cfg.model.web_search_max_calls_per_step = 2
    cfg.scaffold.params["max_steps"] = 3
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD, usage=SEARCHED)

    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    assert llm.web_search_calls == [True, False, False]
    assert any("web search off for the rest of the evaluation" in n for n in result.notes)
    assert repo.get_trajectory(result.run_id)["run"]["web_searches"] == 12  # reported per run


def test_results_per_call_are_bounded_by_the_search_allowance(monkeypatch):
    seen = {}
    cfg = _paper_config()
    cfg.model.web_search = True
    cfg.model.web_search_max_results = 5
    cfg.model.web_search_max_total_results = 40
    cfg.model.web_search_max_calls_per_step = 2
    cfg.scaffold.params["max_steps"] = 1
    llm = MockLLMClient(default=HOLD)
    real = llm.complete

    def spy(system, user, **kw):
        seen.update(kw)
        return real(system, user, **kw)

    monkeypatch.setattr(llm, "complete", spy)
    runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=Repository(make_engine(":memory:")))
    assert seen["web_search_max_total_results"] == 10  # 2 searches of 5 results
    assert seen["web_search_max_uses"] == 2  # and the provider is told the limit itself


def test_position_review_wake_does_not_search_unless_asked_to():
    cfg = _paper_config()
    cfg.model.web_search = True
    cfg.scaffold.params["max_steps"] = 1
    llm = MockLLMClient(default=HOLD)
    kw = dict(client=MockDelphiClient(), llm=llm, session_id="s", wake_reason="position_review")
    runner.run(cfg, repo=Repository(make_engine(":memory:")), **kw)
    cfg.model.web_search_on_position_review = True
    runner.run(cfg, repo=Repository(make_engine(":memory:")), **kw)
    assert llm.web_search_calls == [False, True]
    assert "Web search: you can look up" not in llm.calls[0][1]  # the prompt agrees


def test_earlier_research_is_shown_again_and_an_unchanged_market_is_not_searched():
    """#105: research is kept for the session; no new search while the price is unchanged."""
    cfg = _paper_config()
    cfg.model.web_search = True
    cfg.scaffold.params["max_steps"] = 1
    cfg.market_selection.mode = "explicit"
    client = MockDelphiClient()
    market = next(iter(client._markets.values()))
    cfg.market_selection.market_ids = [market.id]
    repo = Repository(make_engine(":memory:"))
    researched = (
        '{"action":"hold","reasoning":"no edge","market_address":"%s","estimates":{"0":0.5,"1":0.5},'
        '"evidence":[{"claim":"gold close","value":"4,190","source_url":"https://ex.com/gc","as_of":"today"}]}'
        % market.id
    )
    llm = MockLLMClient(responses=[researched], default=HOLD)

    runner.run(cfg, client=client, llm=llm, repo=repo)
    runner.run(cfg, client=client, llm=llm, repo=repo)

    assert llm.web_search_calls == [True, False]
    second_prompt = llm.calls[1][1]
    assert "your earlier research" in second_prompt and "gold close: 4,190" in second_prompt
    assert "Do not search this market again" in second_prompt

    # A price move makes the research stale: search is allowed again.
    market.spot_prices = [min(0.99, p + 0.1) for p in market.spot_prices]
    runner.run(cfg, client=client, llm=llm, repo=repo)
    assert llm.web_search_calls[2] is True
    assert "Do not search this market again" not in llm.calls[2][1]


# ---------------------------------------------------------------- #106 prompt caching
MARKETS = [
    {
        "id": "0xB", "question": "B?", "data_sources": ["https://ex.com/b"],
        "resolution_rules": "Use the close.", "outcomes": ["Yes", "No"],
        "spot_prices": [0.4, 0.6], "implied_probabilities": [0.4, 0.6],
        "prices_as_of": "2026-12-09T10:00:00+00:00", "closes_in": "6h",
    },
    {
        "id": "0xA", "question": "A?", "data_sources": ["https://ex.com/a"],
        "resolution_rules": "Use the open.", "outcomes": ["Yes", "No"],
        "spot_prices": [0.5, 0.5], "implied_probabilities": [0.5, 0.5],
        "prices_as_of": "2026-12-09T10:00:00+00:00", "closes_in": "2d",
    },
]


def test_market_reference_is_identical_when_only_prices_and_order_change():
    before = render_market_reference(MARKETS)
    moved = [dict(m, spot_prices=[0.9, 0.1], prices_as_of="2026-12-09T11:00:00+00:00", closes_in="5h") for m in reversed(MARKETS)]
    assert render_market_reference(moved) == before  # byte-identical: a cache hit
    assert "Use the close." in before and "https://ex.com/a" in before
    assert "0.4" not in before and "prices_as_of" not in before
    state = render_market_lines(moved)
    assert "spot_price=0.9000" in state and "Use the close." not in state


def test_anthropic_calls_mark_the_system_prompt_and_the_reference_for_caching():
    msgs = _messages("anthropic/claude-sonnet-4.5", "SYSTEM", "STATE", "REFERENCE")
    system, user = msgs[0]["content"], msgs[1]["content"]
    assert system == [{"type": "text", "text": "SYSTEM", "cache_control": {"type": "ephemeral"}}]
    assert user[0] == {"type": "text", "text": "REFERENCE", "cache_control": {"type": "ephemeral"}}
    assert "cache_control" not in user[1]
    # Every model reads the same text, cached or not.
    plain = _messages("openai/gpt-4o", "SYSTEM", "STATE", "REFERENCE")
    assert plain[1]["content"] == "".join(p["text"] for p in user) == "REFERENCE\n\nSTATE"
    assert plain[1]["content"] == Prompt(system="SYSTEM", user="STATE", cache_prefix="REFERENCE").full_user()
    assert _messages("openai/gpt-4o", "S", "U", "")[1]["content"] == "U"


def test_consecutive_steps_send_the_same_cached_prefix(repeat_holds, monkeypatch):
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 2
    llm = MockLLMClient(default=HOLD)
    prefixes = []
    real = llm.complete

    def spy(system, user, **kw):
        prefixes.append(kw["cache_prefix"])
        return real(system, user, **kw)

    monkeypatch.setattr(llm, "complete", spy)
    repo = Repository(make_engine(":memory:"))
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    assert len(prefixes) == 2 and prefixes[0] == prefixes[1] and prefixes[0]
    stored = repo.get_trajectory(result.run_id)["steps"][0]["prompt_json"]
    assert stored["user"].startswith(prefixes[0])  # the step row keeps the full message


# ---------------------------------------------------------------- #108 launch estimate
def test_estimate_uses_recorded_calls_and_is_held_by_the_caps(repeat_holds):
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 4
    repo = Repository(make_engine(":memory:"))
    runner.run(cfg, client=MockDelphiClient(), llm=MockLLMClient(default=HOLD, usage={"cost": 0.9}), repo=repo)

    cfg.scaffold.params["max_steps"] = 30
    cfg.model.max_spend_usd = 5.0
    cfg.watch.max_cycles = 48
    cfg.watch.max_session_spend_usd = 200.0
    est = estimate_cost(cfg, continuous=True, repo=repo)

    assert est["per_step_usd"] == pytest.approx(0.9) and "4 recorded calls" in est["basis"]
    assert est["uncapped_usd"] == pytest.approx(0.9 * 30 * 48)  # in the hundreds, like the bad run
    assert est["worst_case_usd"] == 200.0  # 48 evaluations of at most $5, held by the session cap
    assert est["needs_confirmation"] and est["worst_case_usd"] > SPEND_ACK_THRESHOLD_USD
    assert any("Max steps is 30" in w for w in est["warnings"])
    assert any("Without the spend caps" in w for w in est["warnings"])


def test_estimate_without_history_uses_a_stated_default():
    est = estimate_cost(_paper_config(), continuous=False, repo=None)
    assert "no recorded calls" in est["basis"] and est["worst_case_usd"] <= 5.0
    assert not est["needs_confirmation"]


# ---------------------------------------------------------------- API
@pytest.fixture
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from harness.api.app import create_app

    monkeypatch.setenv("DASHBOARD_SETTLE_LOOP", "0")
    db = tmp_path / "h.db"
    Repository.from_sqlite(str(db))
    return TestClient(create_app(db_path=str(db), configs_dir=str(tmp_path / "ui"))), db


def test_bounds_endpoint_serves_the_config_limits(api):
    client, _db = api
    b = client.get("/api/config/bounds").json()
    assert b["max_steps"] == {"default": 10, "min": 1, "max": 30}
    assert b["max_spend_usd"]["default"] == 5.0 and b["market_limit"]["max"] == 25
    assert b["web_search_max_results"]["max"] == 10


def test_spend_endpoint_and_run_list_show_spend_while_recorded(api, monkeypatch):
    client, db = api
    monkeypatch.setenv("HARNESS_DAILY_SPEND_USD", "40")
    cfg = _paper_config()
    cfg.logging.export_jsonl = False
    cfg.scaffold.params["max_steps"] = 1
    result = runner.run(
        cfg, client=MockDelphiClient(), llm=MockLLMClient(default=HOLD, usage={"cost": 0.37}),
        repo=Repository.from_sqlite(str(db)),
    )
    s = client.get("/api/spend").json()
    assert s == {"today_usd": 0.37, "last_hour_usd": 0.37, "daily_cap_usd": 40.0}
    run = next(r for r in client.get("/api/runs").json() if r["run_id"] == result.run_id)
    assert run["spend_usd"] == pytest.approx(0.37) and run["model_calls"] == 1


def test_launch_above_the_threshold_needs_spend_ack(api, monkeypatch):
    client, _db = api
    monkeypatch.delenv("HARNESS_ALLOW_INDEFINITE", raising=False)
    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["watch"]["max_session_spend_usd"] = 100.0
    est = client.post("/api/runs/estimate", json={"config": cfg, "continuous": True}).json()
    assert est["needs_confirmation"] and est["worst_case_usd"] == 100.0
    r = client.post("/api/runs/launch", json={"config": cfg, "continuous": True})
    assert r.status_code == 422 and "spend_ack" in r.json()["detail"]


def test_api_rejects_a_null_free_config_outside_the_bounds(api):
    client, _db = api
    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["model"]["web_search_max_results"] = 20
    r = client.post("/api/configs/validate", json={"config": cfg}).json()
    assert r["valid"] is False and any("web_search_max_results" in e["loc"] for e in r["errors"])


def test_reflection_is_not_called_once_the_session_cap_is_reached(monkeypatch):
    from harness import reflection

    called = []
    monkeypatch.setattr(reflection, "reflect", lambda *a, **k: called.append(1))
    cfg = _paper_config()
    cfg.memory.enabled = True
    cfg.watch.max_session_spend_usd = 0.3
    cfg.scaffold.params["max_steps"] = 1
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD, usage={"cost": 0.4})
    monkeypatch.setattr(reflection, "load_journal", lambda cfg: "")
    cfg.memory.enabled = False
    runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo, session_id="s")  # spends $0.40
    cfg.memory.enabled = True
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo, session_id="s")
    assert called == [] and len(llm.calls) == 1
    assert result.stop_code == "spend_cap_session"


def test_cli_run_needs_yes_spend_above_the_threshold(tmp_path, capsys, monkeypatch):
    import yaml

    from harness import cli

    raw = load_config(EXAMPLE).canonical_dict()
    raw["model"]["max_spend_usd"] = 60.0
    raw["model"]["model_identifier"] = "test/model"
    raw["scaffold"]["params"]["max_steps"] = 30
    raw["logging"]["sqlite_path"] = str(tmp_path / "h.db")
    path = tmp_path / "dear.yaml"
    path.write_text(yaml.safe_dump(raw))
    started = []
    monkeypatch.setattr(runner, "run", lambda config, **kw: started.append(config))

    assert cli.main(["run", "--config", str(path)]) == cli.EXIT_CONFIG
    captured = capsys.readouterr()
    assert "cost estimate" in captured.out and "--yes-spend" in captured.err
    assert started == []
