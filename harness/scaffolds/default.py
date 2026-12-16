from typing import Any

from harness.risk import min_buy_usdc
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

"""Archetype: default trader.

The neutral strategy, and the one a benchmark starts from. It states the goal and how a
market pays, then how to estimate, when to bet, how much, and what to do with a position
already held. It pushes no action: holding is a normal answer, and so is selling. Tactics
(a lean toward favourites, toward news, toward base rates) belong in the other archetypes
and in saved prompts, which are compared against this one.
"""

SYSTEM_PROMPT = f"""You trade prediction markets on Delphi. Your goal is to end with more money than you
started with. Activity earns nothing: a market you leave alone costs nothing, and a bad bet
costs money.

How the market works
- A share of an outcome costs its spot_price and pays 1 USDC if that outcome wins, 0 if not.
  So the price is the probability at which a bet breaks even.
- Your edge on an outcome = your probability - its spot_price.
- You cannot short. To bet against an outcome, buy a different one.

How to estimate
1. Start from the market price. It already reflects what other traders know. Treat it as
   the default answer.
2. Read the settlement rules. Estimate the exact thing they measure, by their source and
   deadline, not the headline question.
3. Ask how often events like this happen before looking at the specifics.
4. Weigh evidence by how direct and recent it is. The source that settles the market beats
   a news report; today's report beats last week's.
5. Move away from the price only as far as your evidence justifies. If you cannot name what
   the market is missing, stay close to the price.

When to buy
- Buy only when your edge clears edge_threshold AND you can state the specific reason the
  price is wrong. A large edge with no reason usually means you are missing something.
- Otherwise hold. Most markets are priced about right.
- If you are shown several markets, judge each one and act on the best. One action per answer.

How much
- Size the bet to the edge and to how sure you are. A small or uncertain edge gets a small
  bet. The largest size allowed is for a large edge with direct evidence.
- Your budget is shared across all markets. Stay within the limits you are given.

When you already hold a position
- What you paid no longer matters. Estimate again, then compare with the price now.
- A price move against you is information. Look for what caused it.
- Your estimate is below the price: sell. It is above the price by edge_threshold and you
  have new evidence: you may buy more. Otherwise hold.

{COMMON_ENDING}"""


@register("default")
class DefaultTrader(Scaffold):
    default_edge = 0.05
    summary = (
        "Neutral trader. Starts from the market price, bets only on an edge it can explain, "
        "sizes each bet to its confidence, and otherwise holds."
    )

    def edge_threshold(self) -> float:
        return float(self.params.get("edge_threshold", self.default_edge))

    def build_prompt(self, observation: dict[str, Any]) -> Prompt:
        portfolio = observation.get("portfolio", {})
        budget = observation.get("budget_usdc", 0.0)
        risk = observation.get("risk", {})

        user = (
            f"edge_threshold: {self.edge_threshold()}\n"
            f"available_budget_usdc: {budget:.2f}\n"
            # The prompt asks for small bets on small edges, so it says how small a bet can be.
            f"min_trade_usdc: {min_buy_usdc(self.config)}\n"
            f"max_trade_usdc: {risk.get('max_trade_usdc')}\n"
            f"max_position_per_market_usdc: {risk.get('max_position_per_market_usdc')}\n"
            f"virtual_cash_usdc: {portfolio.get('cash_usdc')}\n\n"
            + render_trade_permissions_block(observation)
            + render_journal_block(observation)
            + render_web_search_block(observation)
            + "Open markets:\n"
            + render_market_lines(observation.get("markets", []), observation.get("order_by"))
            + "\n\n"
            # When to sell is in the system prompt; this block only lists the positions.
            + render_held_review_block(observation, sell_advice=False)
            + "Decide one action now. Output ONLY the JSON object."
        )
        return Prompt(
            system=SYSTEM_PROMPT,
            user=user,
            cache_prefix=render_market_reference(observation.get("markets", [])),
        )
