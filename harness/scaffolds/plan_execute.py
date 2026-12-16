from typing import Any

from harness.scaffolds.base import (
    COMMON_ENDING,
    Prompt,
    Scaffold,
    register,
    render_held_review_block,
    render_journal_block,
    render_market_lines,
    render_market_reference,
    render_trade_permissions_block,
    render_web_search_block,
)

"""Archetype: plan-then-execute portfolio allocator.

Unlike the greedy single-market analyst (which dumps into the single best edge),
this archetype reasons over the WHOLE set first — ranks opportunities and sketches
a diversified allocation — then emits one action consistent with that plan,
preferring markets it does not already hold. Visibly spreads across markets. Same
buy/sell/hold JSON contract.
"""

SYSTEM_PROMPT = f"""You are a portfolio-minded prediction-market agent on the Delphi testnet that
works in two phases each step:

PHASE 1 — PLAN (think, don't output): rank ALL the open markets by expected value
(your_estimate - spot_price, the price you pay per share), and sketch how you'd allocate the budget across the BEST few
to DIVERSIFY rather than concentrate. Note which markets you already hold and whether any
should be exited.

PHASE 2 — EXECUTE (output): emit ONE action that advances that plan. Prefer adding a NEW position in a
high-EV market you don't already hold over piling more into an existing one. BUY only when the chosen
market's edge >= the edge_threshold. SELL a held position when its edge has flipped / thesis broken
(no shorting). Otherwise HOLD. Respect the budget, max trade size, and per-market cap. One action
per step.

{COMMON_ENDING}"""


@register("plan_execute")
class PlanExecute(Scaffold):
    default_edge = 0.05
    summary = (
        "Portfolio allocator. Ranks every open market first, then spreads buys across the "
        "best few instead of piling into one; prefers markets it does not already hold."
    )

    def edge_threshold(self) -> float:
        # Slightly more willing to act so it can build a diversified book.
        return float(self.params.get("edge_threshold", 0.05))

    def build_prompt(self, observation: dict[str, Any]) -> Prompt:
        portfolio = observation.get("portfolio", {})
        budget = observation.get("budget_usdc", 0.0)
        risk = observation.get("risk", {})

        user = (
            f"edge_threshold: {self.edge_threshold()}\n"
            f"available_budget_usdc: {budget:.2f}\n"
            f"max_trade_usdc: {risk.get('max_trade_usdc')}\n"
            f"max_position_per_market_usdc: {risk.get('max_position_per_market_usdc')}\n"
            f"virtual_cash_usdc: {portfolio.get('cash_usdc')}\n"
            f"invested_per_market_usdc: {portfolio.get('invested_per_market_usdc')}\n\n"
            + render_trade_permissions_block(observation)
            + render_journal_block(observation)
            + render_web_search_block(observation)
            + "Open markets:\n"
            + render_market_lines(observation.get("markets", []), observation.get("order_by"))
            + "\n\n"
            + render_held_review_block(observation)
            + "Plan across all markets, then output ONE diversifying action. Output ONLY the JSON object."
        )
        return Prompt(
            system=SYSTEM_PROMPT,
            user=user,
            cache_prefix=render_market_reference(observation.get("markets", [])),
        )
