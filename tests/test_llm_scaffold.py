"""LLM parsing + scaffold tests."""

from harness.config import HarnessConfig, load_config
from harness.llm.base import Decision, parse_decision
from harness.scaffolds import REGISTRY, get_scaffold
from harness.scaffolds.base import DECISION_JSON_CONTRACT, FACT_CHECK_RULES
from harness.scaffolds.single_market_analyst import example_buy_decision
from tests.test_config import EXAMPLE


def test_parse_plain_json():
    d = parse_decision('{"action":"hold","reasoning":"nope"}')
    assert isinstance(d, Decision) and d.action == "hold"


def test_parse_buy_requires_target():
    # buy without market_address -> invalid -> None
    assert parse_decision('{"action":"buy"}') is None
    ok = parse_decision(
        '{"action":"buy","market_address":"0x1","outcome_idx":0,"size_usdc":5}'
    )
    assert ok is not None and ok.action == "buy" and ok.size_usdc == 5


def test_parse_json_with_prose_and_fences():
    raw = 'Sure! Here is my decision:\n```json\n{"action":"hold","reasoning":"x"}\n```\nThanks.'
    d = parse_decision(raw)
    assert d is not None and d.action == "hold"


def test_parse_garbage_returns_none():
    assert parse_decision("I think we should hold today.") is None
    assert parse_decision("") is None


def test_parse_json_with_brace_inside_reasoning_string():
    # The balanced-span fallback must not miscount braces inside string values.
    raw = (
        'Here is my call:\n'
        '{"action":"buy","reasoning":"buy if p > {x} and edge in {0.1,0.2}",'
        '"market_address":"0x1","outcome_idx":0,"size_usdc":5} -- done'
    )
    d = parse_decision(raw)
    assert d is not None and d.action == "buy" and d.size_usdc == 5
    assert "{x}" in d.reasoning


def test_parse_buy_tolerates_malformed_estimates():
    # `estimates` is non-load-bearing capture — a malformed value must NEVER make an
    # otherwise-valid buy fail to parse (which would force a hold).
    base = '{"action":"buy","market_address":"0x1","outcome_idx":0,"size_usdc":5,%s}'

    # array aligned to outcome index -> coerced to {idx: prob}
    d = parse_decision(base % '"estimates":[0.7,0.3]')
    assert d is not None and d.action == "buy" and d.estimates == {0: 0.7, 1: 0.3}

    # percent strings -> coerced
    d = parse_decision(base % '"estimates":{"0":"70%","1":"30%"}')
    assert d is not None and d.estimates == {0: 0.7, 1: 0.3}

    # non-index keys dropped -> empty -> None, but still a valid buy
    d = parse_decision(base % '"estimates":{"yes":0.7}')
    assert d is not None and d.action == "buy" and d.estimates is None

    # wholly unusable value dropped -> still a valid buy
    d = parse_decision(base % '"estimates":"lots"')
    assert d is not None and d.action == "buy" and d.estimates is None

    # well-formed string-keyed object still works
    d = parse_decision(base % '"estimates":{"0":0.7,"1":0.3}')
    assert d is not None and d.estimates == {0: 0.7, 1: 0.3}


BUILT_IN = ("default", "active_trader", "single_market_analyst", "research_value", "plan_execute")


def test_registry_has_the_built_in_archetypes():
    for name in BUILT_IN:
        assert name in REGISTRY, name
    assert "base" not in REGISTRY  # renamed to active_trader


def test_scaffold_build_prompt_mentions_market():
    cfg = load_config(EXAMPLE)
    scaffold = get_scaffold(cfg)
    obs = {
        "markets": [
            {
                "id": "0xabc",
                "question": "Will it rain?",
                "outcomes": ["Yes", "No"],
                "implied_probabilities": [0.4, 0.6],
                "spot_prices": [0.4, 0.6],
            }
        ],
        "portfolio": {"cash_usdc": 1000.0},
        "budget_usdc": 5.0,
        "risk": {"max_trade_usdc": 5.0, "max_position_per_market_usdc": 20.0},
    }
    prompt = scaffold.build_prompt(obs)
    assert "0xabc" in prompt.user
    assert "edge_threshold" in prompt.user
    # the scaffold's own parse_decision works
    d = scaffold.parse_decision(example_buy_decision("0xabc", 0, 5.0))
    assert d is not None and d.action == "buy"


def test_every_scaffold_receives_enforced_trade_permissions():
    cfg = load_config(EXAMPLE)
    observation = _obs(
        trade_permissions={
            "buys_done": 3,
            "max_buys": 3,
            "buys_remaining": 0,
            "buys_enabled": False,
            "sells_done": 0,
            "max_sells": -1,
            "sells_remaining": None,
            "open_markets": 1,
            "max_open_markets": 1,
            "open_market_slots_remaining": 0,
        }
    )
    observation["markets"][0]["buy_allowed"] = False
    observation["markets"][0]["buy_block_reason"] = "max_buys reached"

    for archetype in BUILT_IN:
        cfg.scaffold.archetype = archetype
        prompt = get_scaffold(cfg).build_prompt(observation).user
        assert "BUY is disabled" in prompt, archetype
        assert 'action="sell"' in prompt, archetype
        assert "BUY DISABLED: max_buys reached" in prompt, archetype


def _obs(**extra):
    base = {
        "markets": [
            {
                "id": "0xabc",
                "question": "Will it rain?",
                "outcomes": ["Yes", "No"],
                "implied_probabilities": [0.4, 0.6],
                "spot_prices": [0.4, 0.6],
            }
        ],
        "portfolio": {"cash_usdc": 1000.0},
        "budget_usdc": 5.0,
        "risk": {"max_trade_usdc": 5.0, "max_position_per_market_usdc": 20.0},
    }
    base.update(extra)
    return base


def test_held_position_review_block_is_gated():
    # A wake that holds otherwise comments on only the one market it acts on. The review
    # block must appear only when the agent actually holds something, name each held market,
    # and re-assert the JSON-only contract so the per-position notes stay inside `reasoning`.
    cfg = load_config(EXAMPLE)
    scaffold = get_scaffold(cfg)

    no_pos = scaffold.build_prompt(_obs()).user
    assert "give a one-line verdict on EACH held position" not in no_pos

    held_obs = _obs(
        markets=[
            {
                "id": "0xheld1",
                "question": "Will it rain?",
                "outcomes": ["Yes", "No"],
                "implied_probabilities": [0.4, 0.6],
                "spot_prices": [0.4, 0.6],
                "position": [{"outcome_idx": 0, "shares": 3.0}],
            },
            {
                "id": "0xheld2",
                "question": "Will it snow?",
                "outcomes": ["Yes", "No"],
                "implied_probabilities": [0.2, 0.8],
                "spot_prices": [0.2, 0.8],
                "position": [{"outcome_idx": 1, "shares": 1.5}],
            },
            {  # an unheld market is NOT listed for review
                "id": "0xopen",
                "question": "Will it hail?",
                "outcomes": ["Yes", "No"],
                "implied_probabilities": [0.5, 0.5],
                "spot_prices": [0.5, 0.5],
            },
        ]
    )
    held = scaffold.build_prompt(held_obs).user
    assert "give a one-line verdict on EACH held position" in held
    assert "Will it rain?" in held and "Will it snow?" in held  # every held market enumerated
    # the unheld market isn't pulled into the review list (it appears once, in Open markets)
    assert held.count("Will it hail?") == 1
    assert "ONLY the JSON object" in held  # JSON-only contract re-asserted


def test_web_search_prompt_block_is_gated():
    # The guidance must appear only when web search is enabled for the run, so a model is
    # never told about a tool it doesn't have. Checked across all three archetypes.
    cfg = load_config(EXAMPLE)
    for archetype in BUILT_IN:
        scaffold = get_scaffold(cfg.model_copy(update={"scaffold": cfg.scaffold.model_copy(update={"archetype": archetype})}))
        off = scaffold.build_prompt(_obs()).user
        on = scaffold.build_prompt(_obs(web_search=True)).user
        assert "recent or breaking developments" not in off, archetype
        assert "recent or breaking developments" in on, archetype


def _with_archetype(name):
    cfg = load_config(EXAMPLE)
    return cfg.model_copy(update={"scaffold": cfg.scaffold.model_copy(update={"archetype": name})})


def test_a_strategy_stored_under_its_old_name_still_runs():
    # "base" was renamed to "active_trader". A saved config, a run and a benchmark that
    # stored the old name must resolve to the same strategy, with the same text.
    raw = load_config(EXAMPLE).canonical_dict()
    raw["scaffold"]["archetype"] = "base"
    assert HarnessConfig.model_validate(raw).scaffold.archetype == "active_trader"

    old = get_scaffold(_with_archetype("base"))  # a name that skipped validation
    new = get_scaffold(_with_archetype("active_trader"))
    assert type(old) is type(new)
    assert old.build_prompt(_obs()).system.startswith("You are a baseline prediction-market trader")
    assert old.edge_threshold() == load_config(EXAMPLE).scaffold.params.get("edge_threshold", 0.03)


def test_every_strategy_gets_the_fact_check_rules_once():
    # Checking a source's date, telling a forecast from a result, confirming a surprise and
    # staying off 0 and 1 are for every strategy, so no strategy can leave them out.
    built_in = [name for name, cls in REGISTRY.items() if not getattr(cls, "prompt_origin", False)]
    assert {"default", "active_trader"} <= set(built_in)
    for name in built_in:
        system = get_scaffold(_with_archetype(name)).build_prompt(_obs()).system
        assert system.count(FACT_CHECK_RULES) == 1, name
        assert system.count("0 or 1") == 1, name  # no strategy repeats the shared rule
        assert system.endswith(DECISION_JSON_CONTRACT), name


def test_the_default_strategy_pushes_no_action():
    scaffold = get_scaffold(_with_archetype("default"))
    prompt = scaffold.build_prompt(_obs())
    system = prompt.system
    # The goal is money, not activity; holding is a normal answer.
    assert "Activity earns nothing" in system
    assert "Otherwise hold. Most markets are priced about right." in system
    # It says how to size, how sure to be and when to sell.
    assert "Size the bet to the edge and to how sure you are" in system
    assert "Do not give a probability of 0 or 1" in system  # from the shared rules
    assert "Your estimate is below the price: sell." in system
    # None of the active trader's pushes toward buying.
    for push in ("prefer a trade over a hold", "perfect hold streak", "HOLD only when"):
        assert push not in system and push not in prompt.user, push
    # The answer format is the shared one.
    assert '"action": "buy" | "sell" | "hold"' in system
    # A small bet is asked for, so the smallest allowed bet is stated.
    assert "min_trade_usdc: " in prompt.user


def test_the_default_strategy_lists_positions_without_advice_on_when_to_sell():
    held = _obs()
    held["markets"][0]["position"] = [{"outcome_idx": 0, "shares": 5.0}]
    default = get_scaffold(_with_archetype("default")).build_prompt(held).user
    active = get_scaffold(_with_archetype("active_trader")).build_prompt(held).user
    assert "You currently hold these positions:" in default
    assert 'To exit, use action="sell"' in default
    assert "odds have moved against a held position" not in default
    # The other strategies keep the text they had.
    assert "odds have moved against a held position (edge gone)" in active
