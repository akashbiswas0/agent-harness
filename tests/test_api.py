import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from harness.api.app import create_app
from harness.config import HarnessConfig, load_config
from harness.runner import RunResult
from harness.store.models import Run
from harness.store.repository import Repository

EXAMPLE = "configs/example.testnet.yaml"
DOWN_SIDECAR = "http://127.0.0.1:59999"  # nothing listening -> graceful degrade


def _seed_db(path: str) -> str:
    cfg = load_config(EXAMPLE)
    cfg.model.model_identifier = "m"
    cfg.logging.sqlite_path = path
    repo = Repository.from_sqlite(path)
    rid = repo.start_run(cfg, "m", wallet_address="0xW")
    repo.write_step(
        rid,
        step_idx=0,
        observation={"markets": [{"id": "0xM", "implied_probabilities": [0.5, 0.5]}]},
        action_type="buy",
        action_params={"market_address": "0xM", "outcome_idx": 0, "estimates": {"0": 0.7, "1": 0.3}},
        action_result={"status": "filled"},
        trade={
            "market_address": "0xM",
            "outcome_idx": 0,
            "side": "buy",
            "shares": 10.0,
            "fill_usdc": 5.0,
            "mode": "paper",
            "simulated": True,
            "status": "filled",
        },
    )
    t = repo.get_trades_for_run(rid)[0]
    repo.update_trade_settlement(
        t.trade_id, market_settled=True, winning_outcome_idx=0, won=True, payout_usdc=10.0
    )
    repo.finalize_run(rid, "completed", pnl=1.0)
    repo.engine.dispose()
    return rid


@pytest.fixture
def app_ctx(tmp_path):
    db = str(tmp_path / "batch.db")
    rid = _seed_db(db)
    app = create_app(
        db_path=db,
        configs_dir=str(tmp_path / "ui"),
        sidecar_base_url=DOWN_SIDECAR,
        dist_dir=None,  # no SPA in tests
    )
    return TestClient(app), rid, db, str(tmp_path)


@pytest.fixture
def sidecar_up(monkeypatch):
    """Pretend the sidecar is reachable. The launch endpoints now gate on it (a real run
    probes the chain at start), so tests that mock the runner still need that gate open —
    the fixture's `app_ctx` points at a DOWN sidecar by default."""
    monkeypatch.setattr("harness.api.sidecar.is_healthy", lambda _base_url: True)


def test_agent_journal_shows_lessons_and_reflection_backlog(app_ctx):
    client, rid, _db, tmp = app_ctx
    agent = client.get(f"/api/runs/{rid}").json()["run"]["agent_name"]

    empty = client.get(f"/api/agents/{agent}/journal").json()
    assert empty["memory_enabled"] is False  # experimental, opt-in
    assert empty["text"] == "" and empty["updated_at"] is None
    assert empty["waiting_trades"] == 1 and empty["reflected_trades"] == 0  # the seeded resolved buy

    from harness.reflection import journal_path_for

    p = journal_path_for(agent, None, _db)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# Lessons\n- Size down on longshots.")
    got = client.get(f"/api/agents/{agent}/journal").json()
    assert got["text"].startswith("# Lessons") and got["updated_at"]

    assert client.get("/api/agents/nobody/journal").status_code == 404


def test_read_endpoints(app_ctx):
    client, rid, _db, _tmp = app_ctx

    assert client.get("/api/health").json()["ok"] is True

    configs = client.get("/api/configs").json()
    assert len(configs) == 1
    assert configs[0]["win_rate"] == 1.0

    runs = client.get("/api/runs").json()
    assert len(runs) == 1 and runs[0]["run_id"] == rid

    m = client.get(f"/api/runs/{rid}/metrics").json()
    assert m["brier"] == round((0.7 - 1) ** 2, 6)  # single winning bet, est 0.7
    assert m["realized_pnl_usdc"] == 5.0
    assert m["n_agent_estimates"] == 1

    traj = client.get(f"/api/runs/{rid}").json()
    assert len(traj["steps"]) == 1 and len(traj["trades"]) == 1

    assert client.get("/api/runs/nope/metrics").status_code == 404


def test_run_page_carries_full_reasoning_per_trade_and_decision(tmp_path):
    """#46: each trade row carries its decision's rationale, and the run page's
    decision log gets it in full; only the Live feed keeps the short version."""
    db = str(tmp_path / "why.db")
    cfg = load_config(EXAMPLE)
    cfg.model.model_identifier = "m"
    cfg.logging.sqlite_path = db
    repo = Repository.from_sqlite(db)
    rid = repo.start_run(cfg, "m")
    why = "Official source shows the threshold already crossed. " * 6  # > 160 chars
    trade = {"market_address": "0xM", "outcome_idx": 0, "side": "buy", "shares": 2.0,
             "fill_usdc": 1.0, "mode": "paper", "simulated": True, "status": "filled"}
    repo.write_step(rid, step_idx=0, observation={}, action_type="buy",
                    action_params={"market_address": "0xM", "outcome_idx": 0, "reasoning": why},
                    action_result={"status": "filled"}, trade=trade)
    repo.write_step(rid, step_idx=1, observation={}, action_type="hold",
                    action_params={"reasoning": "nothing priced wrong"}, action_result={"status": "hold"})
    repo.finalize_run(rid, "completed")
    config_hash = repo.list_runs()[0].config_hash
    repo.engine.dispose()
    client = TestClient(create_app(db_path=db, configs_dir=str(tmp_path / "ui"),
                                   sidecar_base_url=DOWN_SIDECAR, dist_dir=None))

    assert client.get(f"/api/runs/{rid}").json()["trades"][0]["reasoning"] == why
    hist = client.get(f"/api/configs/{config_hash}/history").json()
    assert hist["trades"][0]["reasoning"] == why
    assert {d["reasoning"] for d in hist["decisions"]} == {why, "nothing priced wrong"}
    feed = client.get("/api/activity").json()
    assert max(len(e["reasoning"]) for e in feed) == 160  # Live feed stays trimmed


def test_activity_feed_returns_recent_steps(app_ctx):
    client, rid, _db, _tmp = app_ctx
    events = client.get("/api/activity").json()
    assert events, "seeded run should surface at least one activity event"
    ev = events[0]  # newest first
    assert ev["run_id"] == rid
    assert ev["action_type"] == "buy" and ev["status"] == "filled"
    assert ev["summary"].startswith("BUY") and "outcome 0" in ev["summary"]
    # step_id doubles as an incremental cursor: nothing is newer than the latest step.
    assert client.get(f"/api/activity?since_id={ev['step_id']}").json() == []


def test_api_timestamps_carry_utc_offset(app_ctx):
    """Regression: timestamps round-trip through SQLite, which drops tzinfo. The API must
    re-stamp them as UTC so an offset-less string isn't misread by the browser as *local*
    time (which shifted the Live activity feed's wake times by the viewer's UTC offset)."""
    client, _rid, _db, _tmp = app_ctx

    run = client.get("/api/runs").json()[0]
    assert run["started_at"].endswith("+00:00"), run["started_at"]
    assert run["ended_at"].endswith("+00:00"), run["ended_at"]

    ev = client.get("/api/activity").json()[0]
    assert ev["timestamp"].endswith("+00:00"), ev["timestamp"]

    cfg = client.get("/api/configs").json()[0]
    assert cfg["last_started_at"].endswith("+00:00"), cfg["last_started_at"]


def test_iso_utc_normalizes_naive_and_preserves_aware():
    from datetime import datetime, timezone

    from harness.store.models import iso_utc

    # naive (what SQLite hands back) -> assumed UTC, offset attached
    assert iso_utc(datetime(2026, 6, 27, 11, 29, 28)) == "2026-06-27T11:29:28+00:00"
    # already tz-aware -> offset preserved, not double-applied
    aware = datetime(2026, 6, 27, 11, 29, 28, tzinfo=timezone.utc)
    assert iso_utc(aware) == "2026-06-27T11:29:28+00:00"
    assert iso_utc(None) is None


def test_position_action_flags_classifies_states():
    from harness.api.schemas import position_action_flags

    # settled + held the winning outcome -> redeemable
    assert position_action_flags("settled", False, 1, 1) == (True, False, True)
    # settled + held a losing outcome -> not redeemable, won=False
    assert position_action_flags("settled", False, 0, 1) == (False, False, False)
    # settled with a recognized market but winner unknown -> allow the attempt
    assert position_action_flags("settled", False, 0, None) == (True, False, None)
    # stale wallet position whose market is absent from the current factory -> no action
    assert position_action_flags("settled", False, 0, None, False) == (False, False, None)
    # expired -> liquidatable
    assert position_action_flags("expired", False, 0, None) == (False, True, None)
    # already redeemed/liquidated, or still open -> no action
    assert position_action_flags("settled", True, 1, 1) == (False, False, None)
    assert position_action_flags("open", False, 0, None) == (False, False, None)


def test_market_url_falls_back_to_complete_network_link():
    from harness.api.routers.live import _market_url

    address = "0x1234567890abcdef1234567890abcdef12345678"
    assert _market_url("testnet", address, None) == f"https://testnet.delphi.fyi/markets/{address}"
    assert _market_url("mainnet", address, None) == f"https://delphi.fyi/markets/{address}"


def test_activity_summary_formats_each_branch():
    from harness.api.schemas import _activity_summary

    assert (
        _activity_summary("buy", {"outcome_idx": 1}, {"status": "filled", "shares": 2.0, "fill_usdc": 1.24})
        == "BUY 2.0000 sh · 1.24 USDC · outcome 1"
    )
    assert _activity_summary("hold", {}, {"status": "hold"}) == "hold"
    assert (
        _activity_summary("buy", {}, {"status": "rejected", "reason": "edge below bar"})
        == "buy rejected — edge below bar"
    )


def test_activity_event_names_the_outcome_and_fill(app_ctx):
    client, rid, _db, _tmp = app_ctx
    ev = next(e for e in client.get("/api/activity").json() if e["run_id"] == rid)
    assert ev["side"] == "buy"
    assert ev["market_address"] == "0xM"
    assert ev["outcome_idx"] == 0
    assert ev["shares"] == 10.0 and ev["fill_usdc"] == 5.0
    assert ev["avg_price"] == 0.5


def test_activity_event_falls_back_to_the_stored_trade_row():
    from types import SimpleNamespace

    from harness.api.schemas import ActivityEvent

    step = SimpleNamespace(
        step_id=1,
        run_id="r",
        timestamp=None,
        action_type="buy",
        action_params_json={"market_address": "0xGone", "outcome_idx": 1},
        action_result_json={"status": "filled", "shares": 4.0, "fill_usdc": 1.0},
        observation_json={"markets": []},
        tx_hash=None,
    )
    run = SimpleNamespace(agent_name="a", archetype="base", network="mainnet", mode="paper")
    trade = SimpleNamespace(
        market_question="Will it rain?", outcome_label="No", market_url="https://x", outcome_idx=1
    )
    without = ActivityEvent.from_step(step, run)
    assert without.outcome_label is None and "outcome 1" in without.summary
    ev = ActivityEvent.from_step(step, run, trade)
    assert ev.market_question == "Will it rain?"
    assert ev.outcome_label == "No"
    assert ev.market_url == "https://x"
    assert '"Will it rain?" · No' in ev.summary
    assert ev.avg_price == 0.25


def test_archetypes_and_validate(app_ctx):
    client, _rid, _db, _tmp = app_ctx
    body = client.get("/api/archetypes").json()
    arch = body["archetypes"]
    assert "single_market_analyst" in arch
    # Every registered archetype ships a plain-language summary for the launch form.
    assert set(body["summaries"]) == set(arch)
    assert all(len(s) > 20 for s in body["summaries"].values())

    cfg = load_config(EXAMPLE).canonical_dict()
    good = client.post("/api/configs/validate", json={"config": cfg}).json()
    assert good["valid"] is True and good["config_hash"]

    bad = client.post("/api/configs/validate", json={"config": {"agent": {"name": "x"}}}).json()
    assert bad["valid"] is False and bad["errors"]


def test_live_wallet_degrades_when_sidecar_down(app_ctx):
    client, _rid, _db, _tmp = app_ctx
    w = client.get("/api/live/wallet").json()
    assert w["available"] is False
    assert w["error"]


def test_launch_invalid_config_422(app_ctx):
    client, _rid, _db, _tmp = app_ctx
    assert client.post("/api/runs/launch", json={"config": {"bad": 1}}).status_code == 422


def test_launch_rejected_when_sidecar_down(app_ctx):
    # app_ctx points at a DOWN sidecar. Launching must fail fast with an actionable 409
    # (pointing at the Live page) instead of spawning a job that errors asynchronously.
    client, _rid, _db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()  # paper — still needs the sidecar to read markets
    r = client.post("/api/runs/launch", json={"config": cfg})
    assert r.status_code == 409
    detail = r.json()["detail"].lower()
    assert "sidecar" in detail and "live page" in detail
    # A stable code, so the UI can link to Start sidecar without matching the message.
    assert r.headers["x-error-code"] == "sidecar_down"
    # No job/run was created — only the seeded run remains.
    assert len(client.get("/api/runs").json()) == 1


def test_save_config_writes_yaml(app_ctx):
    client, _rid, _db, tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    r = client.post("/api/configs", json={"name": "my agent!", "config": cfg})
    assert r.status_code == 200
    body = r.json()
    assert body["path"].endswith("my_agent_.yaml")
    from pathlib import Path

    assert Path(body["path"]).is_file()


def test_second_live_agent_is_allowed(app_ctx, sidecar_up):
    client, _rid, db, _tmp = app_ctx
    # Seed a currently-running testnet run directly in the shared DB.
    cfg = load_config(EXAMPLE)
    cfg.mode = "live"
    cfg.model.model_identifier = "m"
    cfg.logging.sqlite_path = db
    repo = Repository.from_sqlite(db)
    repo.start_run(cfg, "m", wallet_address="0xW")  # status defaults to "running"
    repo.engine.dispose()

    # A second live strategy may share the wallet. The sidecar serializes writes.
    live_cfg = load_config(EXAMPLE).canonical_dict()
    live_cfg["mode"] = "live"
    r = client.post("/api/runs/launch", json={"config": live_cfg})
    assert r.status_code == 200


def test_launch_paper_run_executes_via_fake_runner(app_ctx, sidecar_up, monkeypatch):
    client, _rid, db, _tmp = app_ctx

    def fake_run(config, **_kw):
        repo = Repository.from_sqlite(config.logging.sqlite_path)
        rid = repo.start_run(config, "m")
        repo.finalize_run(rid, "completed", pnl=0.0)
        repo.engine.dispose()
        return RunResult(rid, "completed", config.mode, 0, 0.0)

    monkeypatch.setattr("harness.runner.run", fake_run)

    cfg = load_config(EXAMPLE).canonical_dict()  # mode paper
    job = client.post("/api/runs/launch", json={"config": cfg}).json()
    assert job["status"] == "running"

    # Poll the job to completion (the fake finishes fast).
    deadline = time.monotonic() + 5.0
    status = job["status"]
    while time.monotonic() < deadline:
        status = client.get(f"/api/jobs/{job['job_id']}").json()["status"]
        if status in ("completed", "failed", "error"):
            break
        time.sleep(0.05)
    assert status == "completed"
    # The launched run is now retrievable (seed + new = 2).
    assert len(client.get("/api/runs").json()) == 2


def test_settlement_status_reports_what_is_still_pending(app_ctx):
    # The seeded run's trade is settled, so an unsettled one has to be added to see the
    # queue the poller works from.
    client, _rid, db, _tmp = app_ctx
    repo = Repository.from_sqlite(db)
    cfg = load_config(EXAMPLE)
    cfg.model.model_identifier = "m"
    rid = repo.start_run(cfg, "m")
    repo.write_step(
        rid,
        step_idx=0,
        action_type="buy",
        trade={
            "market_address": "0xPENDING",
            "outcome_idx": 0,
            "side": "buy",
            "shares": 3.0,
            "fill_usdc": 2.0,
            "mode": "live",
            "simulated": False,
            "status": "filled",
        },
    )
    repo.engine.dispose()

    s = client.get("/api/settlement").json()
    assert s["unsettled_trades"] == 1 and s["unsettled_markets"] == 1
    assert s["polling"] is False  # no background poller in the test app
    assert s["next_check_at"] is None  # never checked, so it's due immediately


def test_manual_settle_degrades_when_sidecar_down(app_ctx):
    # app_ctx points at a DOWN sidecar: the button must fail fast (409) rather than 500.
    client, _rid, db, _tmp = app_ctx
    repo = Repository.from_sqlite(db)
    cfg = load_config(EXAMPLE)
    cfg.model.model_identifier = "m"
    rid = repo.start_run(cfg, "m")
    repo.write_step(
        rid,
        step_idx=0,
        action_type="buy",
        trade={
            "market_address": "0xPENDING",
            "outcome_idx": 0,
            "side": "buy",
            "shares": 3.0,
            "fill_usdc": 2.0,
            "mode": "live",
            "simulated": False,
            "status": "filled",
        },
    )
    repo.engine.dispose()

    r = client.post("/api/settle")
    assert r.status_code == 409
    assert "sidecar" in r.json()["detail"].lower()


def test_unknown_api_path_returns_404_not_spa(tmp_path):
    # With a built SPA mounted, an unknown /api/* path must 404 (JSON), not serve
    # the HTML shell (which would make the frontend's res.json() choke).
    db = str(tmp_path / "batch.db")
    _seed_db(db)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><div id='root'></div></html>")
    app = create_app(
        db_path=db, configs_dir=str(tmp_path / "ui"), sidecar_base_url=DOWN_SIDECAR, dist_dir=str(dist)
    )
    client = TestClient(app)
    assert client.get("/").status_code == 200            # SPA shell
    assert client.get("/some/spa/route").status_code == 200  # client-side deep link
    assert client.get("/api/does-not-exist").status_code == 404  # NOT the shell
    assert client.get("/api/runs").status_code == 200    # real API still works


def test_live_watch_marker_allows_another_live_launch(app_ctx, sidecar_up):
    # A running live daemon no longer blocks another strategy from sharing the sidecar.
    import os
    from pathlib import Path

    client, _rid, _db, tmp = app_ctx
    Path(tmp, "batch.pid").write_text(str(os.getpid()))  # a live pid (this process)
    Path(tmp, "batch.live").write_text("1")              # ...started with a live agent

    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["mode"] = "live"
    assert client.post("/api/runs/launch", json={"config": cfg}).status_code == 200


def test_watch_start_allows_live_fleet_when_run_active(app_ctx, sidecar_up, monkeypatch):
    import yaml
    from pathlib import Path

    client, _rid, db, tmp = app_ctx
    # Seed a running testnet run in the shared DB.
    cfg = load_config(EXAMPLE)
    cfg.mode = "live"
    cfg.model.model_identifier = "m"
    cfg.logging.sqlite_path = db
    repo = Repository.from_sqlite(db)
    repo.start_run(cfg, "m", wallet_address="0xW")
    repo.engine.dispose()

    # A fleet with multiple explicitly-chosen live traders may start alongside it.
    fleet = Path(tmp) / "fleet"
    fleet.mkdir()
    cfg2 = load_config(EXAMPLE)
    (fleet / "live-a.yaml").write_text(yaml.safe_dump(cfg2.canonical_dict()))
    cfg2.agent.name = "live-b"
    (fleet / "live-b.yaml").write_text(yaml.safe_dump(cfg2.canonical_dict()))
    spawned: dict = {}
    monkeypatch.setattr(
        "harness.api.routers.control.daemon.start",
        lambda argv, **_kw: spawned.setdefault("argv", argv) and 4242,
    )
    r = client.post(
        "/api/watch/start",
        json={"configs_dir": str(fleet), "live": ["live-a", "live-b"]},
    )
    assert r.status_code == 200
    assert spawned["argv"].count("--live") == 2


def test_watch_start_background_scoped_to_selected(app_ctx, sidecar_up, monkeypatch):
    """The background launch daemon runs only the selected configs (explicit --config
    paths) and picks --background (one-shot) vs --watch (continuous) from the flag."""
    import yaml
    from pathlib import Path

    client, _rid, _db, tmp = app_ctx
    fleet = Path(tmp) / "fleet_bg"
    fleet.mkdir()
    cfg = load_config(EXAMPLE)  # paper
    for name in ("alpha", "beta", "gamma"):
        (fleet / f"{name}.yaml").write_text(yaml.safe_dump(cfg.canonical_dict()))

    captured: dict = {}

    def fake_start(argv, *, pid_file, log_file):
        captured["argv"] = list(argv)
        return 4321

    monkeypatch.setattr("harness.daemon.start", fake_start)

    # One-shot background over a subset -> --background, no --watch, only chosen paths.
    r = client.post(
        "/api/watch/start",
        json={"configs_dir": str(fleet), "names": ["alpha", "beta"], "continuous": False},
    )
    assert r.status_code == 200
    assert r.json()["running"] is True and r.json()["pid"] == 4321
    argv = captured["argv"]
    assert "--background" in argv and "--watch" not in argv
    assert "--configs-dir" not in argv
    chosen = [argv[i + 1] for i, a in enumerate(argv) if a == "--config"]
    assert sorted(Path(p).stem for p in chosen) == ["alpha", "beta"]  # gamma excluded
    assert "--all-paper" in argv  # no live trader chosen

    # Continuous over a subset -> --watch instead of --background.
    r2 = client.post(
        "/api/watch/start",
        json={"configs_dir": str(fleet), "names": ["gamma"], "continuous": True},
    )
    assert r2.status_code == 200
    argv2 = captured["argv"]
    assert "--watch" in argv2 and "--background" not in argv2
    assert [argv2[i + 1] for i, a in enumerate(argv2) if a == "--config"][0].endswith("gamma.yaml")


def test_launch_continuous_then_stop(app_ctx, sidecar_up, monkeypatch):
    import threading

    client, _rid, _db, _tmp = app_ctx
    started = threading.Event()

    def fake_watch(config, *, stop_event=None, max_cycles=None, **_kw):
        started.set()
        stop_event.wait(10)  # block until asked to stop (10s safety cap)
        return []

    monkeypatch.setattr("harness.watcher.watch", fake_watch)

    cfg = load_config(EXAMPLE).canonical_dict()  # paper
    job = client.post("/api/runs/launch", json={"config": cfg, "continuous": True}).json()
    assert job["kind"] == "watch" and job["status"] == "running"
    assert started.wait(5)

    # While alive but between wakes (the fake never opens a run), it reads as idle.
    assert client.get(f"/api/jobs/{job['job_id']}").json()["status"] == "idle"

    assert client.post(f"/api/jobs/{job['job_id']}/stop").status_code == 200

    deadline = time.monotonic() + 5.0
    status = "idle"
    while time.monotonic() < deadline:
        status = client.get(f"/api/jobs/{job['job_id']}").json()["status"]
        if status in ("completed", "failed", "error"):
            break
        time.sleep(0.05)
    assert status == "completed"


def test_dashboard_continuous_above_24h_is_refused(app_ctx, sidecar_up, monkeypatch):
    """The 60-day competition limit does not reach dashboard launches: 24h still applies."""
    monkeypatch.delenv("HARNESS_ALLOW_INDEFINITE", raising=False)
    client, _rid, _db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["watch"]["max_runtime_seconds"] = 24 * 3600 + 1
    r = client.post("/api/runs/launch", json={"config": cfg, "continuous": True})
    assert r.status_code == 422
    assert "at most 86400" in r.json()["detail"]


def test_timed_continuous_stops_at_its_deadline_as_completed(app_ctx, sidecar_up, monkeypatch):
    from harness import watcher
    from harness.delphi.mock import MockDelphiClient

    client, _rid, _db, _tmp = app_ctx
    clock = [0.0]

    def fake_run(config, **_kw):
        clock[0] += 10  # each evaluation burns 10s of the 5s budget
        return RunResult("timed-run", "completed", config.mode, 0, None)

    real_watch = watcher.watch
    monkeypatch.setattr("harness.runner.run", fake_run)
    monkeypatch.setattr(
        "harness.watcher.watch",
        lambda config, **kw: real_watch(
            config, client=MockDelphiClient(), llm=object(), repo=object(),
            monotonic=lambda: clock[0], **kw,
        ),
    )

    monkeypatch.setattr("harness.config.MIN_WAKE_INTERVAL_SECONDS", 0)  # no cooldown in this test
    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["watch"].update(max_cycles=40, max_runtime_seconds=5, min_wake_interval_seconds=0)
    job = client.post("/api/runs/launch", json={"config": cfg, "continuous": True}).json()
    assert job["ends_at"] is not None

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        job = client.get(f"/api/jobs/{job['job_id']}").json()
        if job["finished_at"]:
            break
        time.sleep(0.05)
    assert job["status"] == "completed"
    assert job["run_ids"] == ["timed-run"]


def test_saved_config_keeps_max_runtime_seconds(app_ctx):
    client, _rid, _db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["watch"].update(max_cycles=None, max_runtime_seconds=5400)
    assert client.post("/api/configs", json={"name": "timed", "config": cfg}).status_code == 200
    item = client.get("/api/configs/library/item", params={"name": "timed"}).json()
    assert item["config"]["watch"]["max_cycles"] is None
    assert item["config"]["watch"]["max_runtime_seconds"] == 5400


def _seed_running_run(db: str, agent: str = "daemon-agent") -> str:
    """A DB run stuck at status=running with NO in-memory job — how a background
    fleet daemon's (or orphaned) run looks to the dashboard process."""
    cfg = load_config(EXAMPLE)
    cfg.agent.name = agent
    cfg.model.model_identifier = "m"
    repo = Repository.from_sqlite(db)
    rid = repo.start_run(cfg, "m", wallet_address="0xW")
    repo.engine.dispose()
    return rid


def test_stop_run_of_daemon_owned_agent_stops_only_that_agent(app_ctx, monkeypatch):
    """Stopping a run that belongs to the detached background fleet daemon drops that
    agent's stop file for the daemon to pick up — the daemon itself keeps running the
    rest of the fleet, and the DB row is not just flipped while the process trades on."""
    from harness import batch

    client, _rid, db, _tmp = app_ctx
    rid = _seed_running_run(db, agent="daemon-agent")

    calls: dict = {}
    monkeypatch.setattr(
        "harness.api.routers.control.daemon.status", lambda pid_file: (True, 4242)
    )
    monkeypatch.setattr(
        "harness.api.routers.control.daemon.stop",
        lambda pid_file: calls.setdefault("stopped", True) and (True, 4242),
    )

    r = client.post(f"/api/runs/{rid}/stop")
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "daemon"
    assert "stopped" not in calls  # the whole fleet is NOT stopped
    assert batch.stop_file(db, "daemon-agent").exists()
    assert "background-fleet agent" in body["message"].lower()
    # The row is NOT force-finalized — the daemon's own runner finalizes it.
    repo = Repository.from_sqlite(db)
    run = next(x for x in repo.list_runs() if x.run_id == rid)
    repo.engine.dispose()
    assert run.status == "running"


def test_stop_run_without_daemon_finalizes_orphan(app_ctx, monkeypatch):
    client, _rid, db, _tmp = app_ctx
    rid = _seed_running_run(db, agent="orphan-agent")
    monkeypatch.setattr(
        "harness.api.routers.control.daemon.status", lambda pid_file: (False, None)
    )

    r = client.post(f"/api/runs/{rid}/stop")
    assert r.status_code == 200
    assert r.json()["mode"] == "finalize"
    repo = Repository.from_sqlite(db)
    run = next(x for x in repo.list_runs() if x.run_id == rid)
    repo.engine.dispose()
    assert run.status == "stopped"


def test_stop_all_also_stops_background_daemon(app_ctx, monkeypatch):
    client, _rid, db, _tmp = app_ctx
    calls: dict = {}
    monkeypatch.setattr(
        "harness.api.routers.control.daemon.status", lambda pid_file: (True, 4242)
    )
    monkeypatch.setattr(
        "harness.api.routers.control.daemon.stop",
        lambda pid_file: calls.setdefault("stopped", True) and (True, 4242),
    )

    r = client.post("/api/jobs/stop-all")
    assert r.status_code == 200
    body = r.json()
    assert calls.get("stopped") is True
    assert "background fleet daemon" in body["message"]
    assert body["signaled_jobs"] >= 1  # the daemon counts as a signaled stop


def test_wake_endpoint_signals_continuous_agent(app_ctx, sidecar_up, monkeypatch):
    """POST /jobs/{id}/wake forces a continuous agent to evaluate now: it sets the wake
    event the watcher waits on — and it works while the agent reads as 'idle' (sleeping),
    which is the whole point of a manual wake."""
    import threading

    client, _rid, _db, _tmp = app_ctx
    started = threading.Event()
    captured: dict = {}

    def fake_watch(config, *, stop_event=None, wake_event=None, **_kw):
        captured["wake"] = wake_event
        started.set()
        stop_event.wait(10)  # block until asked to stop (10s safety cap)
        return []

    monkeypatch.setattr("harness.watcher.watch", fake_watch)

    cfg = load_config(EXAMPLE).canonical_dict()  # paper
    job = client.post("/api/runs/launch", json={"config": cfg, "continuous": True}).json()
    assert started.wait(5)

    # Sleeping between wakes -> display status is "idle"; the wake button must still work.
    assert client.get(f"/api/jobs/{job['job_id']}").json()["status"] == "idle"
    assert not captured["wake"].is_set()

    r = client.post(f"/api/jobs/{job['job_id']}/wake")
    assert r.status_code == 200
    assert captured["wake"].is_set()  # the watcher was signalled to evaluate now

    client.post(f"/api/jobs/{job['job_id']}/stop")


def test_wake_endpoint_rejects_unknown_and_non_watch(app_ctx, sidecar_up, monkeypatch):
    """An unknown job is a 404; a one-shot `run` (not a continuous agent) is a 409 — only a
    running watch job is wakeable."""
    from harness.runner import RunResult

    client, _rid, _db, _tmp = app_ctx
    assert client.post("/api/jobs/does-not-exist/wake").status_code == 404

    monkeypatch.setattr(
        "harness.runner.run",
        lambda config, **_kw: RunResult("run-x", "completed", "paper", 0, 0.0),
    )
    cfg = load_config(EXAMPLE).canonical_dict()
    job = client.post("/api/runs/launch", json={"config": cfg}).json()  # one-shot run
    assert job["kind"] == "run"
    assert client.post(f"/api/jobs/{job['job_id']}/wake").status_code == 409


def test_continuous_job_accumulates_run_history(app_ctx, sidecar_up, monkeypatch):
    """A continuous (watch) job records every wake's run, so an idle agent's full
    decision history (and its latest run) stays retrievable from the job."""
    import threading

    from harness.runner import RunResult

    client, _rid, _db, _tmp = app_ctx
    did_wakes = threading.Event()
    calls = {"n": 0}

    def fake_run(config, **_kw):
        calls["n"] += 1
        return RunResult(
            run_id=f"run-{calls['n']}", status="completed", mode="paper",
            trades=0, final_pnl_usdc=0.0,
        )

    def fake_watch(config, *, stop_event=None, max_cycles=None, run_fn=None, **_kw):
        run_fn(config, client=None, llm=None, repo=None)  # wake 1
        run_fn(config, client=None, llm=None, repo=None)  # wake 2
        did_wakes.set()
        stop_event.wait(10)  # block until asked to stop (10s safety cap)
        return []

    monkeypatch.setattr("harness.runner.run", fake_run)
    monkeypatch.setattr("harness.watcher.watch", fake_watch)

    cfg = load_config(EXAMPLE).canonical_dict()  # paper
    job = client.post("/api/runs/launch", json={"config": cfg, "continuous": True}).json()
    assert did_wakes.wait(5)

    info = client.get(f"/api/jobs/{job['job_id']}").json()
    assert info["run_ids"] == ["run-1", "run-2"]  # full history across wakes
    assert info["run_id"] == "run-2"  # latest drives the existing "open" link

    client.post(f"/api/jobs/{job['job_id']}/stop")


def test_continuous_job_surfaces_and_clears_rate_limited_wake(app_ctx, sidecar_up, monkeypatch):
    """A throttled wake (LLM 429) is recorded as `last_wake_error` on the still-alive
    continuous job — so it isn't invisible behind the 'idle' badge — and the next good wake
    clears it. (Regression for the idle-agent-with-buried-rate-limit report.)"""
    import threading

    from harness.runner import RunResult

    client, _rid, _db, _tmp = app_ctx
    did_throttled = threading.Event()
    proceed = threading.Event()
    did_recovered = threading.Event()
    calls = {"n": 0}

    def fake_run(config, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return RunResult(
                "run-1", "failed", "paper", 0, None,
                error="LLM provider rate-limited the request (429): slow down",
            )
        return RunResult("run-2", "completed", "paper", 0, 0.0)

    def fake_watch(config, *, stop_event=None, run_fn=None, **_kw):
        run_fn(config, client=None, llm=None, repo=None)  # throttled wake
        did_throttled.set()
        proceed.wait(10)                                  # let the test observe it
        run_fn(config, client=None, llm=None, repo=None)  # recovered wake
        did_recovered.set()
        stop_event.wait(10)
        return []

    monkeypatch.setattr("harness.runner.run", fake_run)
    monkeypatch.setattr("harness.watcher.watch", fake_watch)

    cfg = load_config(EXAMPLE).canonical_dict()  # paper
    job = client.post("/api/runs/launch", json={"config": cfg, "continuous": True}).json()

    assert did_throttled.wait(5)
    info = client.get(f"/api/jobs/{job['job_id']}").json()
    assert info["status"] == "idle"                       # the agent is still alive
    assert "429" in (info["last_wake_error"] or "")       # ...but the throttle is visible

    proceed.set()
    assert did_recovered.wait(5)
    info = client.get(f"/api/jobs/{job['job_id']}").json()
    assert info["last_wake_error"] is None                # cleared by the good wake

    client.post(f"/api/jobs/{job['job_id']}/stop")


def test_memory_toggle_round_trips_through_validation(app_ctx):
    client, _rid, _db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["memory"] = {"enabled": False}
    r = client.post("/api/configs/validate", json={"config": cfg})
    assert r.json()["valid"] is True


def test_library_lists_most_recently_run_first(app_ctx):
    client, _rid, db, _tmp = app_ctx
    base = load_config(EXAMPLE).canonical_dict()

    def save(name: str) -> HarnessConfig:
        cfg = {**base, "agent": {**base["agent"], "name": f"agent-{name}"}}  # one hash per config
        assert client.post("/api/configs", json={"name": name, "config": cfg}).status_code == 200
        return HarnessConfig.model_validate(cfg)

    configs = {name: save(name) for name in ("Zulu", "alpha", "bravo", "Charlie", "delta")}
    never_run = [c["name"] for c in client.get("/api/configs/library").json()["configs"]]
    # Nothing has run: by name, ignoring case (a plain sort would put Charlie and Zulu first).
    assert never_run == ["alpha", "bravo", "Charlie", "delta", "Zulu"]

    repo = Repository.from_sqlite(db)
    older = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
    newer = datetime(2026, 11, 3, 9, 0, tzinfo=timezone.utc)
    # delta ran twice; its latest run is the newest of all.
    starts = (("delta", older), ("Zulu", older + timedelta(hours=1)), ("delta", newer))
    run_ids = [repo.start_run(configs[name], "mock-model") for name, _ in starts]
    with Session(repo.engine) as s:
        for run_id, (_, started) in zip(run_ids, starts):
            run = s.get(Run, run_id)
            run.started_at = started
            s.add(run)
        s.commit()
    repo.engine.dispose()

    rows = client.get("/api/configs/library").json()["configs"]
    assert [c["name"] for c in rows] == ["delta", "Zulu", "alpha", "bravo", "Charlie"]
    assert rows[0]["last_run_at"] == "2026-11-03T09:00:00+00:00"
    assert rows[1]["last_run_at"] == "2026-11-01T10:00:00+00:00"
    assert all(c["last_run_at"] is None for c in rows[2:])


def test_library_lists_without_a_database(tmp_path):
    client = TestClient(
        create_app(
            db_path=str(tmp_path / "missing.db"),
            configs_dir=str(tmp_path / "ui"),
            sidecar_base_url=DOWN_SIDECAR,
            dist_dir=None,
        )
    )
    cfg = load_config(EXAMPLE).canonical_dict()
    assert client.post("/api/configs", json={"name": "solo", "config": cfg}).status_code == 200
    rows = client.get("/api/configs/library").json()["configs"]
    assert [(c["name"], c["last_run_at"]) for c in rows] == [("solo", None)]


def test_library_crud_and_traversal_guard(app_ctx):
    client, _rid, _db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    assert client.post("/api/configs", json={"name": "alpha", "config": cfg}).status_code == 200
    assert client.post("/api/configs", json={"name": "beta", "config": cfg}).status_code == 200

    lst = client.get("/api/configs/library").json()
    names = {c["name"] for c in lst["configs"]}
    assert {"alpha", "beta"} <= names
    assert all(c["valid"] for c in lst["configs"])

    item = client.get("/api/configs/library/item", params={"name": "alpha"}).json()
    assert item["name"] == "alpha"
    assert item["config"]["agent"]["name"]

    # path-traversal and missing-file guards
    assert client.get("/api/configs/library/item", params={"name": "../x"}).status_code == 400
    assert client.get("/api/configs/library/item", params={"name": "ghost"}).status_code == 404

    assert client.delete("/api/configs/library/item", params={"name": "alpha"}).status_code == 200
    remaining = {c["name"] for c in client.get("/api/configs/library").json()["configs"]}
    assert "alpha" not in remaining and "beta" in remaining


def test_launch_selected_subset(app_ctx, sidecar_up, monkeypatch):
    from harness.batch import AgentResult

    client, _rid, _db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    client.post("/api/configs", json={"name": "alpha", "config": cfg})
    client.post("/api/configs", json={"name": "beta", "config": cfg})

    captured: dict = {}

    def fake_run_batch(items, *, db_path=None, **_kw):
        captured["labels"] = sorted(label for label, _ in items)
        return [
            AgentResult(
                label=label, agent_name="a", archetype="x", mode="paper",
                run_id="r", status="completed", trades=0,
            )
            for label, _ in items
        ]

    monkeypatch.setattr("harness.batch.run_batch", fake_run_batch)

    job = client.post("/api/batch/launch", json={"names": ["alpha"], "all_paper": True}).json()
    assert job["kind"] == "batch"

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if client.get(f"/api/jobs/{job['job_id']}").json()["status"] != "running":
            break
        time.sleep(0.05)
    assert captured.get("labels") == ["alpha"]  # only the selected config was launched

    # a non-existent selected name is a hard 404 (not a silent whole-dir launch)
    assert (
        client.post("/api/batch/launch", json={"names": ["ghost"], "all_paper": True}).status_code
        == 404
    )


def test_fleet_launches_refuse_a_spend_cap_above_the_server_limit(app_ctx, sidecar_up, monkeypatch):
    client, _rid, _db, _tmp = app_ctx
    monkeypatch.setenv("HARNESS_MAX_RUN_SPEND_USD", "2")
    cfg = load_config(EXAMPLE).canonical_dict()  # model.max_spend_usd is 5.0
    client.post("/api/configs", json={"name": "alpha", "config": cfg})
    monkeypatch.setattr("harness.batch.run_batch", lambda items, **_kw: [])
    monkeypatch.setattr("harness.api.routers.control.daemon.start", lambda argv, **_kw: 4242)

    batch = client.post("/api/batch/launch", json={"names": ["alpha"], "all_paper": True})
    assert batch.status_code == 422
    assert "server limit" in batch.json()["detail"]

    background = client.post("/api/watch/start", json={"names": ["alpha"], "continuous": False})
    assert background.status_code == 422
    assert "server limit" in background.json()["detail"]


def test_batch_job_owns_member_runs_while_they_are_still_trading(app_ctx, sidecar_up, monkeypatch):
    """A fleet is one job; its members must not look ownerless while they trade.

    The dashboard used to attach run ids only after every agent finished, so Live
    labeled in-flight batch members as orphaned even though the batch job was alive.
    """
    from harness.batch import AgentResult

    client, _rid, db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    cfg["agent"]["name"] = "alpha-agent"
    client.post("/api/configs", json={"name": "alpha", "config": cfg})
    cfg["agent"]["name"] = "beta-agent"
    client.post("/api/configs", json={"name": "beta", "config": cfg})

    started = threading.Event()
    release = threading.Event()

    def fake_run_batch(items, *, db_path=None, on_started=None, **_kw):
        repo = Repository.from_sqlite(db_path)
        results = []
        for label, c in items:
            rid = repo.start_run(c, "m")
            if on_started:
                on_started(rid)
            results.append(
                AgentResult(
                    label=label, agent_name=c.agent.name, archetype="x", mode=c.mode,
                    run_id=rid, status="completed", trades=0,
                )
            )
        started.set()
        release.wait(timeout=5)
        repo.engine.dispose()
        return results

    monkeypatch.setattr("harness.batch.run_batch", fake_run_batch)

    job = client.post("/api/batch/launch", json={"names": ["alpha", "beta"]}).json()
    try:
        assert job["agent_names"] == ["alpha-agent", "beta-agent"]
        assert started.wait(timeout=5)

        body = client.get(f"/api/jobs/{job['job_id']}").json()
        assert len(body["run_ids"]) == 2
        live = client.get("/api/live/runs").json()
        assert {r["agent_name"] for r in live} >= {"alpha-agent", "beta-agent"}

        # Stop one member must signal the still-alive batch job, not finalize an "orphan".
        rid = body["run_ids"][0]
        stopped = client.post(f"/api/runs/{rid}/stop").json()
        assert stopped["mode"] == "signal"
        assert stopped["job_id"] == job["job_id"]
    finally:
        release.set()


def test_launch_with_live_selection(app_ctx, sidecar_up, monkeypatch):
    from harness.batch import AgentResult

    client, _rid, _db, _tmp = app_ctx
    cfg = load_config(EXAMPLE).canonical_dict()
    client.post("/api/configs", json={"name": "alpha", "config": cfg})
    client.post("/api/configs", json={"name": "beta", "config": cfg})

    captured: dict = {}

    def fake_run_batch(items, *, db_path=None, **_kw):
        captured["modes"] = {label: c.mode for label, c in items}
        return [
            AgentResult(
                label=label, agent_name="a", archetype="x", mode=c.mode,
                run_id="r", status="completed", trades=0,
            )
            for label, c in items
        ]

    monkeypatch.setattr("harness.batch.run_batch", fake_run_batch)

    job = client.post(
        "/api/batch/launch", json={"names": ["alpha", "beta"], "live": "beta"}
    ).json()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if client.get(f"/api/jobs/{job['job_id']}").json()["status"] != "running":
            break
        time.sleep(0.05)
    assert captured["modes"] == {"alpha": "paper", "beta": "live"}  # one live, rest paper

    # a live trader that isn't among the selected configs is rejected
    assert (
        client.post("/api/batch/launch", json={"names": ["alpha"], "live": "beta"}).status_code
        == 400
    )


def test_batch_launch_allows_live_fleet_when_run_active(app_ctx, sidecar_up, monkeypatch):
    # Library "Launch Fleet (N)" (#29): a running live agent must not block a fleet launch
    # with "a live run is already in progress" — the sidecar serializes wallet writes.
    from harness.batch import AgentResult

    client, _rid, db, _tmp = app_ctx
    cfg = load_config(EXAMPLE)
    cfg.mode = "live"
    cfg.model.model_identifier = "m"
    cfg.logging.sqlite_path = db
    repo = Repository.from_sqlite(db)
    repo.start_run(cfg, "m", wallet_address="0xW")
    repo.engine.dispose()

    saved = load_config(EXAMPLE).canonical_dict()
    client.post("/api/configs", json={"name": "alpha", "config": saved})
    client.post("/api/configs", json={"name": "beta", "config": saved})
    monkeypatch.setattr(
        "harness.batch.run_batch",
        lambda items, **_kw: [
            AgentResult(
                label=label, agent_name="a", archetype="x", mode=c.mode,
                run_id="r", status="completed", trades=0,
            )
            for label, c in items
        ],
    )
    r = client.post(
        "/api/batch/launch", json={"names": ["alpha", "beta"], "live": ["alpha", "beta"]}
    )
    assert r.status_code == 200, r.text
    # let the job finish while run_batch is still patched
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if client.get(f"/api/jobs/{r.json()['job_id']}").json()["status"] != "running":
            break
        time.sleep(0.05)


def test_sidecar_status_reports_offline_when_down(app_ctx):
    client, _rid, _db, _tmp = app_ctx
    s = client.get("/api/sidecar/status").json()
    assert s["running"] is False
    assert s["healthy"] is False  # nothing listening on the test port


def test_sidecar_networks_reports_configured(app_ctx, monkeypatch):
    client, _rid, _db, _tmp = app_ctx
    # "configured" requires BOTH the wallet key and the API key for that network.
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", "0x" + "ab" * 32)
    monkeypatch.setenv("MAINNET_WALLET_PRIVATE_KEY", "0x" + "cd" * 32)
    monkeypatch.setenv("TESTNET_API_KEY", "tk")
    monkeypatch.setenv("MAINNET_API_KEY", "mk")
    monkeypatch.setenv("ALLOW_MAINNET", "1")
    n = client.get("/api/sidecar/networks").json()
    assert n["testnet_configured"] is True
    assert n["mainnet_configured"] is True
    assert n["mainnet_allowed"] is True
    assert n["current_network"] is None  # sidecar is down in tests


def test_sidecar_networks_needs_both_keys(app_ctx, monkeypatch):
    # A wallet key without the matching API key (or vice versa) is NOT configured — the
    # selector and the launch gate share this notion, so they can't disagree.
    client, _rid, _db, _tmp = app_ctx
    monkeypatch.setenv("TESTNET_WALLET_PRIVATE_KEY", "0x" + "ab" * 32)
    monkeypatch.delenv("TESTNET_API_KEY", raising=False)
    assert client.get("/api/sidecar/networks").json()["testnet_configured"] is False


def test_sidecar_networks_mainnet_absent(app_ctx, monkeypatch):
    client, _rid, _db, _tmp = app_ctx
    monkeypatch.delenv("MAINNET_WALLET_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("MAINNET_API_KEY", raising=False)
    monkeypatch.delenv("ALLOW_MAINNET", raising=False)
    n = client.get("/api/sidecar/networks").json()
    assert n["mainnet_configured"] is False
    assert n["mainnet_allowed"] is False


def test_sidecar_start_stop_blocked_while_live_run_active(app_ctx):
    client, _rid, db, _tmp = app_ctx
    # Seed a currently-running live run so the swap guard trips (and no node is spawned).
    cfg = load_config(EXAMPLE)
    cfg.mode = "live"
    cfg.model.model_identifier = "m"
    cfg.logging.sqlite_path = db
    repo = Repository.from_sqlite(db)
    repo.start_run(cfg, "m", wallet_address="0xW")  # status defaults to "running"
    repo.engine.dispose()

    assert client.post("/api/sidecar/start", json={"network": "mainnet"}).status_code == 409
    assert client.post("/api/sidecar/stop", json={}).status_code == 409


def test_auth_guards_write_endpoints(tmp_path):
    db = str(tmp_path / "batch.db")
    _seed_db(db)
    app = create_app(
        db_path=db,
        configs_dir=str(tmp_path / "ui"),
        sidecar_base_url=DOWN_SIDECAR,
        auth_token="secret",
        dist_dir=None,
    )
    client = TestClient(app)
    cfg = load_config(EXAMPLE).canonical_dict()

    # Reads + validate stay open.
    assert client.get("/api/runs").status_code == 200
    assert client.post("/api/configs/validate", json={"config": cfg}).status_code == 200

    # Writes require the token.
    assert client.post("/api/configs", json={"name": "x", "config": cfg}).status_code == 401
    ok = client.post(
        "/api/configs",
        json={"name": "x", "config": cfg},
        headers={"X-Dashboard-Token": "secret"},
    )
    assert ok.status_code == 200


def test_run_detail_timestamps_carry_utc_offset(app_ctx):
    # SQLite drops tzinfo; an offset-less ISO string is parsed as local time by
    # browsers, shifting every time the dashboard shows by the viewer's UTC offset.
    from datetime import datetime, timedelta

    client, rid, _db, _tmp = app_ctx
    body = client.get(f"/api/runs/{rid}").json()
    stamps = [body["run"]["started_at"], body["run"]["ended_at"]]
    stamps += [s["timestamp"] for s in body["steps"]] + [t["created_at"] for t in body["trades"]]
    for s in stamps:
        assert datetime.fromisoformat(s).utcoffset() == timedelta(0), s


def test_opening_a_run_never_waits_on_the_sidecar(app_ctx, monkeypatch):
    """#40: the run page's two GETs are store reads. They used to ask the sidecar about
    every unresolved market first, so the page hung for seconds before it rendered."""
    client, rid, _db, _tmp = app_ctx

    def no_sidecar(*_a, **_k):
        raise AssertionError("run page GET reached the sidecar")

    monkeypatch.setattr("harness.delphi.client.HttpDelphiClient.__init__", no_sidecar)
    assert client.get(f"/api/runs/{rid}").status_code == 200
    assert client.get(f"/api/runs/{rid}/metrics").status_code == 200
