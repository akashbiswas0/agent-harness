from harness.scaffolds.base import REGISTRY, Prompt, Scaffold, get_scaffold, register

from harness.scaffolds import default  # noqa: E402,F401
from harness.scaffolds import baseline  # noqa: E402,F401
from harness.scaffolds import single_market_analyst  # noqa: E402,F401
from harness.scaffolds import research_value  # noqa: E402,F401
from harness.scaffolds import plan_execute  # noqa: E402,F401

"""Scaffold package. Importing it registers all built-in archetypes."""

__all__ = ["REGISTRY", "Prompt", "Scaffold", "get_scaffold", "register"]
