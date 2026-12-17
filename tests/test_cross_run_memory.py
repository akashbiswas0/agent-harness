"""Cross-run memory (#51): seed a new agent from another agent's journal, drain a large
reflection backlog, and read the with/without-journal comparison from the CLI."""

from pathlib import Path

from harness import cli, reflection, runner
from harness.delphi.mock import MockDelphiClient
from harness.llm.mock import MockLLMClient
from harness.store.db import make_engine
from harness.store.repository import Repository
from tests.test_reflection import MARKET, _add_market, _cfg, _resolve, _seed_filled_trade

LESSON = "# Lessons\n- Quote the settling source, not news sites."


def _fresh(tmp_path, name="fresh-002", **mem):
    """An agent on the default journal location under tmp_path, memory on."""
    cfg = _cfg(tmp_path, **mem)
    cfg.memory.journal_path = None
    cfg.logging.sqlite_path = str(tmp_path / "harness.db")
    cfg.agent.name = name
    return cfg


def _write_source(tmp_path, text=LESSON, name="veteran-001") -> Path:
    p = reflection.journal_path_for(name, None, str(tmp_path / "harness.db"))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def _reflect(cfg, llm=None):
    repo = Repository(make_engine(":memory:"))
    return reflection.reflect(cfg, client=MockDelphiClient(), llm=llm or MockLLMClient(), repo=repo)


# seeding
def test_new_agent_starts_from_the_source_journal_and_leaves_it_untouched(tmp_path):
    src = _write_source(tmp_path)
    cfg = _fresh(tmp_path, seed_from="veteran-001")
    llm = MockLLMClient()

    out = _reflect(cfg, llm)
    assert out.seed_note == f"memory: started from journal {src}"
    assert out.called_llm is False and llm.calls == []  # no history: seeding costs nothing
    assert reflection.load_journal(cfg) == LESSON
    assert reflection.journal_path(cfg) != src  # its own copy...
    reflection._write_journal(cfg, "# mine now")
    assert src.read_text() == LESSON  # ...so its later rewrites never touch the source


def test_seed_never_overwrites_an_existing_journal(tmp_path):
    _write_source(tmp_path)
    cfg = _fresh(tmp_path, seed_from="veteran-001")
    reflection._write_journal(cfg, "# already learned")

    assert _reflect(cfg).seed_note is None
    assert reflection.load_journal(cfg) == "# already learned"


def test_missing_or_empty_source_journal_is_a_noop(tmp_path):
    cfg = _fresh(tmp_path, seed_from="nobody")
    assert "has no journal" in _reflect(cfg).seed_note  # a typo is visible, not silent
    assert not reflection.journal_path(cfg).exists()

    _write_source(tmp_path, text="  \n", name="blank")
    cfg.memory.seed_from = "blank"
    assert "is empty" in _reflect(cfg).seed_note
    assert not reflection.journal_path(cfg).exists()


def test_unreadable_source_journal_does_not_block_settlement(tmp_path):
    src = _write_source(tmp_path)
    src.write_bytes(b"\xff\xfe not utf-8")
    cfg = _fresh(tmp_path, seed_from="veteran-001")
    repo = Repository(make_engine(":memory:"))
    client = MockDelphiClient()
    _seed_filled_trade(repo, cfg)
    _resolve(client, MARKET, 0)

    out = reflection.reflect(cfg, client=client, llm=MockLLMClient(responses=["# J"]), repo=repo)
    assert "unreadable" in out.seed_note
    assert out.settled == 1 and out.reflected == 1


def test_seed_from_self_or_unset_does_nothing(tmp_path):
    _write_source(tmp_path, name="fresh-002")
    assert _reflect(_fresh(tmp_path, seed_from="fresh-002")).seed_note is None
    assert _reflect(_fresh(tmp_path)).seed_note is None


def test_seeded_lesson_reaches_the_first_decision(tmp_path):
    _write_source(tmp_path)
    cfg = _fresh(tmp_path, seed_from="veteran-001")
    cfg.logging.export_jsonl = False
    cfg.scaffold.params["max_steps"] = 1
    llm = MockLLMClient(responses=['{"action":"hold","reasoning":"no edge"}'])

    result = runner.run(
        cfg, client=MockDelphiClient(), llm=llm, repo=Repository(make_engine(":memory:"))
    )
    assert result.status == "completed"
    assert len(llm.calls) == 1  # the decision only
    assert "Quote the settling source" in llm.calls[0][1]
    assert any(n.startswith("memory: started from journal") for n in result.notes)


def test_seed_from_is_off_by_default_and_keeps_config_identity(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg.memory.seed_from is None
    before = cfg.config_hash()
    cfg.memory.seed_from = "veteran-001"
    assert cfg.config_hash() != before


# scale: a large backlog stays bounded per pass and drains with --max-passes
def _backlog(tmp_path, n_markets):
    cfg = _cfg(tmp_path, max_trades_per_reflection=20)
    cfg.logging.sqlite_path = str(tmp_path / "harness.db")
    repo = Repository.from_sqlite(cfg.logging.sqlite_path)
    client = MockDelphiClient()
    for i in range(n_markets):
        m = f"0x{i:040x}"
        _add_market(client, m)
        _seed_filled_trade(repo, cfg, market=m, reasoning=f"reason-{i} " + "x" * 2000)
        _resolve(client, m, i % 2)
    repo.engine.dispose()
    return cfg, client


def test_huge_history_keeps_each_reflection_prompt_bounded(tmp_path):
    cfg, client = _backlog(tmp_path, 120)
    repo = Repository.from_sqlite(cfg.logging.sqlite_path)
    llm = MockLLMClient(default="# J\n- " + "y" * 10_000)  # an oversized journal every time

    outs = [reflection.reflect(cfg, client=client, llm=llm, repo=repo) for _ in range(7)]
    assert [o.reflected for o in outs] == [20] * 6 + [0]
    assert len(llm.calls) == 6
    sizes = [len(user) for _, user in llm.calls]
    # Pass size depends on the 20-case cap and journal max_chars, not on the backlog.
    assert max(sizes) < 2 * min(sizes)
    assert len(reflection.load_journal(cfg)) <= cfg.memory.max_chars


def test_cli_reflect_max_passes_drains_the_backlog(tmp_path, monkeypatch, capsys):
    cfg, client = _backlog(tmp_path, 45)
    llm = MockLLMClient(default="# J")
    monkeypatch.setattr(cli, "load_config", lambda _p: cfg)
    monkeypatch.setattr("harness.delphi.client.HttpDelphiClient", lambda: client)
    monkeypatch.setattr("harness.llm.openrouter_client.client_for", lambda _m: llm)

    assert cli.main(["reflect", "--config", "x.yaml"]) == 0
    out = capsys.readouterr().out
    assert "reflected: 20" in out and "still queued: 25" in out

    assert cli.main(["reflect", "--config", "x.yaml", "--max-passes", "10"]) == 0
    out = capsys.readouterr().out
    assert "reflected: 25" in out and "still queued" not in out
    assert len(llm.calls) == 3


def test_cli_reflect_stops_at_the_spend_cap_and_rejects_zero_passes(tmp_path, monkeypatch, capsys):
    cfg, client = _backlog(tmp_path, 45)
    cfg.model.max_spend_usd = 0.01
    llm = MockLLMClient(default="# J", usage={"total_tokens": 15, "cost": 0.01})
    monkeypatch.setattr(cli, "load_config", lambda _p: cfg)
    monkeypatch.setattr("harness.delphi.client.HttpDelphiClient", lambda: client)
    monkeypatch.setattr("harness.llm.openrouter_client.client_for", lambda _m: llm)

    assert cli.main(["reflect", "--config", "x.yaml", "--max-passes", "0"]) != 0
    assert cli.main(["reflect", "--config", "x.yaml", "--max-passes", "10"]) == 0
    out = capsys.readouterr().out
    assert len(llm.calls) == 1 and "stopped at model.max_spend_usd" in out


def test_cli_reflect_reports_a_seed_without_claiming_unchanged(tmp_path, monkeypatch, capsys):
    _write_source(tmp_path)
    cfg = _fresh(tmp_path, seed_from="veteran-001")
    monkeypatch.setattr(cli, "load_config", lambda _p: cfg)
    monkeypatch.setattr("harness.delphi.client.HttpDelphiClient", MockDelphiClient)

    assert cli.main(["reflect", "--config", "x.yaml"]) == 0
    out = capsys.readouterr().out
    assert "started from journal" in out and "unchanged" not in out
    assert f"journal: {reflection.journal_path(cfg)}" in out


def test_cli_reflect_with_no_settled_trades(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    cfg.logging.sqlite_path = str(tmp_path / "harness.db")
    repo = Repository.from_sqlite(cfg.logging.sqlite_path)
    _seed_filled_trade(repo, cfg)  # never resolves
    repo.engine.dispose()
    monkeypatch.setattr(cli, "load_config", lambda _p: cfg)
    monkeypatch.setattr("harness.delphi.client.HttpDelphiClient", MockDelphiClient)

    assert cli.main(["reflect", "--config", "x.yaml", "--max-passes", "5"]) == 0
    out = capsys.readouterr().out
    assert "nothing new to learn from" in out and "still queued" not in out
    assert not Path(cfg.memory.journal_path).exists()
