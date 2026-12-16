"""User-defined archetypes: a system prompt and a default edge bar, saved as YAML.

The runner still owns market rendering, the journal, trade permissions, web search,
the shared fact-checking rules and the buy/sell/hold JSON contract. A saved archetype
only supplies the personality text and the edge threshold the prompt tells the model to clear.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from harness.scaffolds.base import (
    COMMON_ENDING,
    REGISTRY,
    RENAMED,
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

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_DEFAULT_CLOSING = "Decide a single action now. Output ONLY the JSON object."


class PromptArchetypeError(ValueError):
    """A saved archetype failed validation or would overwrite a built-in."""


@dataclass(frozen=True)
class PromptSpec:
    name: str
    summary: str
    system_prompt: str
    edge_threshold: float = 0.08
    closing_line: str = ""

    def to_yaml(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "summary": self.summary,
            "system_prompt": self.system_prompt,
            "edge_threshold": self.edge_threshold,
        }
        if self.closing_line.strip():
            data["closing_line"] = self.closing_line.strip()
        return data


def archetypes_dir() -> Path:
    return Path(os.environ.get("ARCHETYPES_DIR", "data/archetypes"))


def is_prompt_archetype(name: str) -> bool:
    cls = REGISTRY.get(name)
    return bool(cls is not None and getattr(cls, "prompt_origin", False))


def prompt_spec_for(name: str) -> PromptSpec | None:
    cls = REGISTRY.get(name)
    spec = getattr(cls, "prompt_spec", None) if cls is not None else None
    return spec if isinstance(spec, PromptSpec) else None


def validate_spec(spec: PromptSpec) -> PromptSpec:
    name = spec.name.strip()
    summary = spec.summary.strip()
    system = spec.system_prompt.strip()
    closing = spec.closing_line.strip()
    if not NAME_RE.match(name):
        raise PromptArchetypeError(
            "name must be 2–41 characters: a lowercase letter, then lowercase letters, "
            "digits, or underscores"
        )
    if name in REGISTRY and not is_prompt_archetype(name):
        raise PromptArchetypeError(f"'{name}' is a built-in archetype and cannot be replaced")
    if name in RENAMED:
        raise PromptArchetypeError(
            f"'{name}' is the old name of the built-in archetype '{RENAMED[name]}' and cannot be used"
        )
    if len(summary) < 20 or len(summary) > 400:
        raise PromptArchetypeError("summary must be 20–400 characters")
    if len(system) < 40 or len(system) > 8000:
        raise PromptArchetypeError("system_prompt must be 40–8000 characters")
    if not 0 <= spec.edge_threshold <= 1:
        raise PromptArchetypeError("edge_threshold must be between 0 and 1")
    if len(closing) > 400:
        raise PromptArchetypeError("closing_line must be at most 400 characters")
    return PromptSpec(name, summary, system, float(spec.edge_threshold), closing)


def register_prompt_archetype(spec: PromptSpec) -> type[Scaffold]:
    """Install or replace a prompt archetype in the live registry."""
    spec = validate_spec(spec)
    edge_default = spec.edge_threshold
    closing = spec.closing_line or _DEFAULT_CLOSING
    system = f"{spec.system_prompt}\n\n{COMMON_ENDING}"

    class _PromptArchetype(Scaffold):
        prompt_origin = True
        prompt_spec = spec
        summary = spec.summary
        default_edge = edge_default

        def edge_threshold(self) -> float:
            return float(self.params.get("edge_threshold", edge_default))

        def build_prompt(self, observation: dict[str, Any]) -> Prompt:
            portfolio = observation.get("portfolio", {})
            budget = observation.get("budget_usdc", 0.0)
            risk = observation.get("risk", {})
            user = (
                f"edge_threshold: {self.edge_threshold()}\n"
                f"available_budget_usdc: {budget:.2f}\n"
                f"max_trade_usdc: {risk.get('max_trade_usdc')}\n"
                f"max_position_per_market_usdc: {risk.get('max_position_per_market_usdc')}\n"
                f"virtual_cash_usdc: {portfolio.get('cash_usdc')}\n\n"
                + render_trade_permissions_block(observation)
                + render_journal_block(observation)
                + render_web_search_block(observation)
                + "Open markets:\n"
                + render_market_lines(observation.get("markets", []), observation.get("order_by"))
                + "\n\n"
                + render_held_review_block(observation)
                + closing
            )
            return Prompt(
            system=system,
            user=user,
            cache_prefix=render_market_reference(observation.get("markets", [])),
        )

    _PromptArchetype.__name__ = f"Prompt_{spec.name}"
    register(spec.name)(_PromptArchetype)
    return _PromptArchetype


def _read_spec(path: Path) -> PromptSpec:
    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        raise PromptArchetypeError(f"{path.name} is not a mapping")
    try:
        edge = float(raw.get("edge_threshold", 0.08))
    except (TypeError, ValueError) as e:
        raise PromptArchetypeError(f"{path.name}: edge_threshold must be a number") from e
    return validate_spec(
        PromptSpec(
            name=str(raw.get("name") or path.stem),
            summary=str(raw.get("summary") or ""),
            system_prompt=str(raw.get("system_prompt") or ""),
            edge_threshold=edge,
            closing_line=str(raw.get("closing_line") or ""),
        )
    )


def load_prompt_archetypes(directory: Path | None = None) -> list[str]:
    """Register every YAML archetype in the directory. Missing dir is a no-op.

    Files that fail validation are skipped so one bad save cannot take down the
    dashboard. Built-in names are never replaced.
    """
    directory = (directory or archetypes_dir()).resolve()
    if not directory.is_dir():
        return []
    loaded: list[str] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.yaml")):
        try:
            spec = _read_spec(path)
            if spec.name != path.stem:
                continue
        except PromptArchetypeError:
            continue
        if spec.name in REGISTRY and not is_prompt_archetype(spec.name):
            continue
        register_prompt_archetype(spec)
        seen.add(spec.name)
        loaded.append(spec.name)
    for name in [n for n, cls in list(REGISTRY.items()) if getattr(cls, "prompt_origin", False)]:
        if name not in seen:
            REGISTRY.pop(name, None)
    return loaded


def save_prompt_archetype(spec: PromptSpec, directory: Path | None = None) -> Path:
    spec = validate_spec(spec)
    directory = (directory or archetypes_dir()).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{spec.name}.yaml"
    path.write_text(yaml.safe_dump(spec.to_yaml(), sort_keys=False))
    register_prompt_archetype(spec)
    return path


def delete_prompt_archetype(name: str, directory: Path | None = None) -> None:
    if name not in REGISTRY or not is_prompt_archetype(name):
        raise PromptArchetypeError(f"no saved archetype '{name}'")
    directory = (directory or archetypes_dir()).resolve()
    path = directory / f"{name}.yaml"
    if path.is_file():
        path.unlink()
    REGISTRY.pop(name, None)
