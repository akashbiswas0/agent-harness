"""Dashboard-saved archetypes: a system prompt and a default edge bar."""

import pytest
from fastapi.testclient import TestClient

from harness.api.app import create_app
from harness.config import HarnessConfig, load_config
from harness.scaffolds.base import REGISTRY, get_scaffold
from harness.scaffolds.prompt_library import (
    PromptArchetypeError,
    PromptSpec,
    delete_prompt_archetype,
    save_prompt_archetype,
)

EXAMPLE = "configs/example.testnet.yaml"

SYSTEM = (
    "You are a skeptical news trader. Anchor on what already happened, ignore hype, "
    "and only buy when the crowd is clearly wrong."
)
SUMMARY = "Skeptical news trader. Ignores hype and only buys a clear crowd error."


@pytest.fixture
def archetypes_dir(tmp_path, monkeypatch):
    d = tmp_path / "archetypes"
    d.mkdir()
    monkeypatch.setenv("ARCHETYPES_DIR", str(d))
    yield d
    # Drop files, then sync the registry so later tests don't see this name.
    from harness.scaffolds.prompt_library import load_prompt_archetypes

    for path in d.glob("*.yaml"):
        path.unlink()
    load_prompt_archetypes(d)


def _spec(**overrides) -> PromptSpec:
    data = dict(
        name="news_skeptic",
        summary=SUMMARY,
        system_prompt=SYSTEM,
        edge_threshold=0.12,
        closing_line="Act only on a finished story.",
    )
    data.update(overrides)
    return PromptSpec(**data)


def test_saved_prompt_is_selectable_and_keeps_the_json_contract(archetypes_dir):
    save_prompt_archetype(_spec(), archetypes_dir)
    cfg = load_config(EXAMPLE)
    cfg.scaffold.archetype = "news_skeptic"
    cfg.scaffold.params.pop("edge_threshold", None)
    scaffold = get_scaffold(cfg)
    prompt = scaffold.build_prompt(
        {
            "markets": [{"id": "0xabc", "question": "Rain?", "outcomes": ["Yes", "No"]}],
            "portfolio": {"cash_usdc": 100.0},
            "budget_usdc": 10.0,
            "risk": {"max_trade_usdc": 5.0, "max_position_per_market_usdc": 20.0},
        }
    )
    assert "skeptical news trader" in prompt.system
    assert "Check the date of every source." in prompt.system  # the shared rules
    assert '"action": "buy" | "sell" | "hold"' in prompt.system
    assert "edge_threshold: 0.12" in prompt.user
    assert "Act only on a finished story." in prompt.user
    assert "0xabc" in prompt.user

    cfg.scaffold.params["edge_threshold"] = 0.2
    overridden = get_scaffold(cfg).build_prompt(
        {"markets": [], "portfolio": {}, "budget_usdc": 0, "risk": {}}
    )
    assert "edge_threshold: 0.2" in overridden.user


def test_launch_config_accepts_saved_archetype(archetypes_dir):
    save_prompt_archetype(_spec(), archetypes_dir)
    raw = load_config(EXAMPLE).canonical_dict()
    raw["scaffold"]["archetype"] = "news_skeptic"
    cfg = HarnessConfig.model_validate(raw)
    assert cfg.scaffold.archetype == "news_skeptic"


def test_cannot_replace_a_builtin(archetypes_dir):
    with pytest.raises(PromptArchetypeError, match="built-in"):
        save_prompt_archetype(_spec(name="default"), archetypes_dir)
    assert not getattr(REGISTRY["default"], "prompt_origin", False)


def test_cannot_take_the_old_name_of_a_renamed_builtin(archetypes_dir):
    # "base" still resolves to active_trader for stored configs, so a saved prompt may
    # not claim it.
    with pytest.raises(PromptArchetypeError, match="old name"):
        save_prompt_archetype(_spec(name="base"), archetypes_dir)
    assert "base" not in REGISTRY


def test_delete_removes_it_from_the_registry(archetypes_dir):
    save_prompt_archetype(_spec(), archetypes_dir)
    assert "news_skeptic" in REGISTRY
    delete_prompt_archetype("news_skeptic", archetypes_dir)
    assert "news_skeptic" not in REGISTRY
    assert not (archetypes_dir / "news_skeptic.yaml").exists()


def test_api_create_list_and_reject_builtin(archetypes_dir, tmp_path):
    app = create_app(
        db_path=str(tmp_path / "batch.db"),
        configs_dir=str(tmp_path / "ui"),
        sidecar_base_url="http://127.0.0.1:59999",
        dist_dir=None,
    )
    client = TestClient(app)
    created = client.post(
        "/api/archetypes",
        json={
            "name": "news_skeptic",
            "summary": SUMMARY,
            "system_prompt": SYSTEM,
            "edge_threshold": 0.12,
        },
    )
    assert created.status_code == 200, created.text
    body = client.get("/api/archetypes").json()
    assert "news_skeptic" in body["archetypes"]
    assert "news_skeptic" in body["custom"]
    assert body["summaries"]["news_skeptic"] == SUMMARY
    assert body["edge_defaults"]["news_skeptic"] == 0.12
    assert body["edge_defaults"]["research_value"] == 0.15
    assert "default" in body["archetypes"]
    assert "default" not in body["custom"]
    assert body["edge_defaults"]["default"] == 0.05

    blocked = client.post(
        "/api/archetypes",
        json={"name": "default", "summary": SUMMARY, "system_prompt": SYSTEM, "edge_threshold": 0.1},
    )
    assert blocked.status_code == 422

    gone = client.delete("/api/archetypes/news_skeptic")
    assert gone.status_code == 200
    assert "news_skeptic" not in client.get("/api/archetypes").json()["archetypes"]
