"""Model spend per run (#78): the reported cost is kept, summed, shown, and capped."""

import pytest
from openai.types.chat import ChatCompletion

from harness import runner
from harness.config import ModelCfg
from harness.delphi.mock import MockDelphiClient
from harness.llm.mock import MockLLMClient
from harness.llm.openrouter_client import OpenRouterClient
from harness.metrics import compute_run_metrics, llm_usages, model_spend
from harness.store.db import make_engine
from harness.store.repository import Repository
from tests.test_runner_paper import _paper_config

HOLD = '{"action": "hold", "reasoning": "no edge"}'


@pytest.fixture(autouse=True)
def _let_holds_repeat(monkeypatch):
    """These tests count model calls across a run of holds, so lift the hold stops (#101)."""
    calls = iter(range(10**6))
    monkeypatch.setattr(runner, "_observation_fingerprint", lambda obs: str(next(calls)))
    monkeypatch.setattr(runner, "DEFAULT_MAX_CONSECUTIVE_HOLDS", 5)


def test_cost_survives_model_dump_into_step_usage(monkeypatch):
    # OpenRouter puts `cost` in the usage block; the typed SDK model must keep it.
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    c = OpenRouterClient()
    resp = ChatCompletion.model_validate(
        {
            "id": "gen-1",
            "object": "chat.completion",
            "created": 0,
            "model": "openai/gpt-4o-mini",
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": HOLD}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.0123},
        }
    )
    monkeypatch.setattr(c._client.chat.completions, "create", lambda *a, **k: resp)
    out = c.complete("sys", "usr", model_identifier="openai/gpt-4o-mini")
    assert out.usage["cost"] == pytest.approx(0.0123)


def test_spend_sums_steps_shadows_and_run_calls_and_counts_missing_cost():
    rows = [
        {"llm_usage_json": {"cost": 0.5}},  # run row: reflection
        {"llm_usage_json": None},  # run row with no out-of-loop call
        {
            "llm_usage_json": {"cost": 0.25},
            "action_params_json": {"shadow_without_journal": {"usage": {"cost": 0.1}}},
        },
        {"llm_usage_json": {"total_tokens": 9}, "action_params_json": None},  # no cost reported
        {"llm_usage_json": {"cost": 0.15}, "action_params_json": {"shadow_noise": {"error": "x"}}},
    ]
    assert model_spend(llm_usages(rows)) == (pytest.approx(1.0), 1)


def test_no_reported_cost_is_none_not_zero():
    # A response with tokens but no reported cost: never read as free.
    assert model_spend([{"total_tokens": 10}, {}]) == (None, 2)
    assert model_spend([]) == (None, 0)


def test_spend_cap_stops_the_run_before_the_call_that_would_pass_it():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 10
    cfg.model.max_spend_usd = 0.25
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD, usage={"total_tokens": 15, "cost": 0.1})

    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    # After two calls $0.20 is spent and the next is projected at $0.10: $0.30 would
    # pass the cap, so the third call is never made (#100: checked before, not after).
    assert len(llm.calls) == 2
    assert result.status == "completed"
    assert result.stop_code == "spend_cap_run" and result.spend_usd == pytest.approx(0.2)
    reason = repo.get_trajectory(result.run_id)["run"]["stop_reason"]
    assert reason.startswith("stopped: spend_cap_run")
    assert reason in result.notes
    m = compute_run_metrics(repo, result.run_id)
    assert m.model_spend_usd == pytest.approx(0.2)
    assert m.model_calls_unreported == 0


def test_run_row_keeps_running_totals(monkeypatch):
    """#107: spend, calls, searches and tokens are on the run row after every call."""
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 3
    repo = Repository(make_engine(":memory:"))
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 50,
        "prompt_tokens_details": {"cached_tokens": 800},
        "cost": 0.02,
        "server_tool_use_details": {"web_search_requests": 1},
    }
    seen = []
    real = repo.add_run_usage

    def spy(run_id, u):
        real(run_id, u)
        seen.append(repo.get_trajectory(run_id)["run"]["spend_usd"])

    monkeypatch.setattr(repo, "add_run_usage", spy)
    result = runner.run(cfg, client=MockDelphiClient(), llm=MockLLMClient(default=HOLD, usage=usage), repo=repo)

    run = repo.get_trajectory(result.run_id)["run"]
    assert seen == [pytest.approx(0.02), pytest.approx(0.04), pytest.approx(0.06)]
    assert (run["model_calls"], run["web_searches"]) == (3, 3)
    assert (run["prompt_tokens"], run["cached_tokens"], run["completion_tokens"]) == (3000, 2400, 150)


def test_session_cap_counts_earlier_evaluations_of_the_session():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 5
    cfg.watch.max_session_spend_usd = 0.5
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD, usage={"cost": 0.2})

    first = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo, session_id="s1")
    assert first.stop_code == "spend_cap_session" and len(llm.calls) == 2  # 0.4 + 0.2 > 0.5
    # A new evaluation of the same session starts already at the cap: no call at all.
    second = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo, session_id="s1")
    assert second.stop_code == "spend_cap_session" and len(llm.calls) == 2
    # Another session is not affected.
    other = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo, session_id="s2")
    assert len(llm.calls) == 4 and other.spend_usd == pytest.approx(0.4)


def test_daily_cap_holds_across_processes(tmp_path, monkeypatch):
    """Two repositories on one database file stand in for two processes."""
    monkeypatch.setenv("HARNESS_DAILY_SPEND_USD", "0.5")
    db = str(tmp_path / "h.db")
    cfg = _paper_config()
    cfg.logging.export_jsonl = False
    cfg.scaffold.params["max_steps"] = 5
    llm = MockLLMClient(default=HOLD, usage={"cost": 0.2})

    one = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=Repository.from_sqlite(db))
    assert one.stop_code == "spend_cap_day" and len(llm.calls) == 2
    cfg.agent.name = "another-agent"
    two = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=Repository.from_sqlite(db))
    assert two.stop_code == "spend_cap_day" and len(llm.calls) == 2  # no call at all
    reason = Repository.from_sqlite(db).get_trajectory(two.run_id)["run"]["stop_reason"]
    assert "spend_cap_day" in reason and "HARNESS_DAILY_SPEND_USD" in reason


def test_parse_retry_is_not_made_past_the_cap():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 1
    cfg.model.max_spend_usd = 0.15
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default="not json", usage={"cost": 0.1})

    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    assert len(llm.calls) == 1  # the retry would have been a second $0.10 call
    step = repo.get_trajectory(result.run_id)["steps"][0]
    assert step["action_type"] == "hold" and "no retry" in step["action_params_json"]["reasoning"]


def test_calls_under_the_cap_run_as_before():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 4
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD, usage={"total_tokens": 15, "cost": 0.5})

    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    assert len(llm.calls) == 4
    assert repo.get_trajectory(result.run_id)["run"]["stop_reason"] is None
    assert compute_run_metrics(repo, result.run_id).model_spend_usd == pytest.approx(2.0)


def test_cap_never_triggers_without_reported_cost():
    cfg = _paper_config()
    cfg.model.max_spend_usd = 0.01
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD)  # mock usage carries tokens only, like a direct key

    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    assert len(llm.calls) == 4
    m = compute_run_metrics(repo, result.run_id)
    assert (m.model_spend_usd, m.model_calls_unreported) == (None, 4)


def test_default_cap_does_not_change_config_hash():
    # Existing configs must keep their hash, or History would split their records.
    cfg = _paper_config()
    before = cfg.config_hash()
    assert cfg.model.max_spend_usd == 5.0  # required now (#100): the default, never null
    cfg.model.max_spend_usd = 2.0
    assert cfg.config_hash() != before
    cfg.model.max_spend_usd = 5.0
    assert cfg.config_hash() == before
    assert ModelCfg(max_spend_usd=None).max_spend_usd == 5.0


def test_cap_must_be_positive():
    with pytest.raises(ValueError):
        ModelCfg(max_spend_usd=0)


def test_dashboard_metrics_and_history_expose_spend(tmp_path):
    from fastapi.testclient import TestClient

    from harness.api.app import create_app

    db = tmp_path / "h.db"
    cfg = _paper_config()
    cfg.logging.sqlite_path = str(db)
    repo = Repository.from_sqlite(str(db))
    llm = MockLLMClient(default=HOLD, usage={"total_tokens": 15, "cost": 0.02})
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    api = TestClient(create_app(db_path=str(db), configs_dir=str(tmp_path / "ui")))
    m = api.get(f"/api/runs/{result.run_id}/metrics").json()
    assert m["model_spend_usd"] == pytest.approx(0.08)
    h = api.get(f"/api/configs/{cfg.config_hash()}/history").json()
    assert h["metrics"]["model_spend_usd"] == pytest.approx(0.08)


def test_reflection_cost_counts_toward_the_run_and_its_cap(monkeypatch):
    from harness import reflection

    monkeypatch.setattr(
        reflection,
        "reflect",
        lambda *a, **k: reflection.ReflectionOutcome(0, 0, True, None, usage={"cost": 0.4}),
    )
    cfg = _paper_config()
    cfg.memory.enabled = True
    cfg.model.max_spend_usd = 0.3
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD, usage={"total_tokens": 15, "cost": 0.1})

    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    assert llm.calls == []  # reflection alone already reached the cap
    assert compute_run_metrics(repo, result.run_id).model_spend_usd == pytest.approx(0.4)


# BYOK (#99): OpenRouter reports its own fee in `cost` (0 here) and the provider's charge
# in `cost_details.upstream_inference_cost`. Shape copied from the post-mortem run.
BYOK_USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 10,
    "total_tokens": 110,
    "cost": 0,
    "is_byok": True,
    "cost_details": {
        "upstream_inference_cost": 0.436044,
        "upstream_inference_prompt_cost": 0.348784,
        "upstream_inference_completions_cost": 0.05726,
    },
}


def test_byok_cost_reads_the_upstream_charge():
    from harness.metrics import usage_cost

    assert usage_cost(BYOK_USAGE) == pytest.approx(0.436044)
    # A BYOK fee on top of the upstream charge is added, not dropped.
    assert usage_cost({**BYOK_USAGE, "cost": 0.02}) == pytest.approx(0.456044)
    # Non-BYOK: `cost` already includes the upstream charge, so it is not counted twice.
    non_byok = {"cost": 0.5, "is_byok": False, "cost_details": {"upstream_inference_cost": 0.5}}
    assert usage_cost(non_byok) == pytest.approx(0.5)
    assert usage_cost({"cost": 0.0123}) == pytest.approx(0.0123)
    assert usage_cost({"total_tokens": 9}) is None


def test_a_parse_retry_counts_both_calls_byok_charge():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 1
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(responses=["not json", HOLD], usage=BYOK_USAGE)
    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)
    assert len(llm.calls) == 2
    assert compute_run_metrics(repo, result.run_id).model_spend_usd == pytest.approx(2 * 0.436044)


def test_spend_cap_stops_a_byok_run():
    cfg = _paper_config()
    cfg.scaffold.params["max_steps"] = 10
    cfg.model.max_spend_usd = 1.0
    repo = Repository(make_engine(":memory:"))
    llm = MockLLMClient(default=HOLD, usage=BYOK_USAGE)

    result = runner.run(cfg, client=MockDelphiClient(), llm=llm, repo=repo)

    # Two calls cost $0.87; a third at $0.44 would pass $1.00, so it is not made.
    assert len(llm.calls) == 2
    assert repo.get_trajectory(result.run_id)["run"]["stop_reason"].startswith(
        "stopped: spend_cap_run"
    )
    m = compute_run_metrics(repo, result.run_id)
    assert m.model_spend_usd == pytest.approx(2 * 0.436044)
    assert m.model_calls_unreported == 0
