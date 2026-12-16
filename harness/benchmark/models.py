from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field as PydanticField, model_validator
from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel

from harness.store.models import UTCDateTime, _utcnow

"""
Benchmark tables and the shared rules of one benchmark.

A snapshot is a fixed list of markets. A benchmark runs contestants on one snapshot. Every
contestant sees the same price readings and answers one call per market (a forecast row).
"""

# Fixed for every benchmark, so they are never a difference between contestants.
TEMPERATURE = 0.2
MAX_TOKENS = 16000
# Set per benchmark, shared by its contestants.
DEFAULT_MAX_RECHECKS_PER_MARKET = 2
MAX_RECHECKS_LIMIT = 3
DEFAULT_SEARCHES_PER_CALL = 5
MAX_SEARCHES_PER_CALL = 5
# A market with an outcome priced at or above this is decided: nothing left to forecast.
DECIDED_PROBABILITY = 0.95
MIN_MARKETS = 5
MAX_MARKETS = 100
MAX_CONTESTANTS = 6
DEFAULT_MAX_POSITION_USDC = 50.0
DEFAULT_MIN_EDGE = 0.05
DEFAULT_SPEND_CAP_USD = 5.0
RECHECK_CHOICES = (0.05, 0.10, 0.20)


class BenchmarkRules(BaseModel):
    """The settings every contestant of one benchmark shares."""

    # How much each contestant may put into markets in total. None = markets x largest position.
    budget_usdc: Optional[float] = PydanticField(None, gt=0)
    max_position_usdc: float = PydanticField(DEFAULT_MAX_POSITION_USDC, gt=0)
    # A buy is refused unless the contestant's probability beats the price by this much.
    min_edge: float = PydanticField(DEFAULT_MIN_EDGE, ge=0, le=1)
    # Re-ask every contestant when a market's probability moves this far. None = off.
    recheck_points: Optional[float] = 0.10
    # The most times one market is put to the contestants again.
    max_rechecks_per_market: int = PydanticField(
        DEFAULT_MAX_RECHECKS_PER_MARKET, ge=1, le=MAX_RECHECKS_LIMIT
    )
    web_search: bool = True
    # The most web searches in one call. None = no limit is sent, which is what benchmarks
    # started before this setting existed ran with (see `Benchmark.rules`).
    max_searches_per_call: Optional[int] = PydanticField(
        DEFAULT_SEARCHES_PER_CALL, ge=1, le=MAX_SEARCHES_PER_CALL
    )
    # Model-call spend allowed per contestant over the whole benchmark, in USD.
    spend_cap_usd: float = PydanticField(DEFAULT_SPEND_CAP_USD, gt=0)

    @model_validator(mode="after")
    def _known_recheck_choice(self) -> "BenchmarkRules":
        if self.recheck_points is not None and self.recheck_points not in RECHECK_CHOICES:
            raise ValueError(
                f"recheck_points must be one of {list(RECHECK_CHOICES)} or null (off), "
                f"got {self.recheck_points}"
            )
        return self

    def calls_per_market(self) -> int:
        """The most calls one contestant can make about one market."""
        return 1 + self.rechecks_allowed()

    def rechecks_allowed(self) -> int:
        """Re-checks one market can get: none when the price trigger is off."""
        return self.max_rechecks_per_market if self.recheck_points else 0

    def search_limit(self) -> Optional[int]:
        """The most searches one call may make, or None when search is off or unlimited."""
        return self.max_searches_per_call if self.web_search else None


class Snapshot(SQLModel, table=True):
    __tablename__ = "snapshots"

    snapshot_id: str = Field(primary_key=True)
    name: str
    network: str
    created_at: datetime = Field(default_factory=_utcnow, sa_type=UTCDateTime)
    # The request that produced it: categories, closes_within_hours, count, choose_by,
    # skip_decided and the seed of the random draw.
    filters_json: Optional[dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    requested_count: int = 0
    matched_count: int = 0   # markets that passed the filters, before choosing
    unpriced_count: int = 0  # matched markets dropped because no price could be read
    # Set when a benchmark starts on it: the market list can no longer change.
    locked: bool = False


class SnapshotMarket(SQLModel, table=True):
    __tablename__ = "snapshot_markets"

    id: Optional[int] = Field(default=None, primary_key=True)
    snapshot_id: str = Field(foreign_key="snapshots.snapshot_id", index=True)
    position: int  # the order contestants are asked in
    market_address: str
    question: Optional[str] = None
    category: Optional[str] = None
    outcomes_json: Optional[list[str]] = Field(default=None, sa_column=Column(JSON))
    resolves_at: Optional[str] = None
    rules: Optional[str] = None  # the market's settlement rules, as the chain reports them
    data_sources_json: Optional[list[str]] = Field(default=None, sa_column=Column(JSON))
    market_url: Optional[str] = None
    # Prices when the snapshot was generated. For display: contestants trade at readings.
    spot_prices_json: Optional[list[float]] = Field(default=None, sa_column=Column(JSON))
    implied_probabilities_json: Optional[list[float]] = Field(default=None, sa_column=Column(JSON))
    winning_outcome_idx: Optional[int] = None
    resolved_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)


class Benchmark(SQLModel, table=True):
    __tablename__ = "benchmarks"

    benchmark_id: str = Field(primary_key=True)
    name: str
    snapshot_id: str = Field(foreign_key="snapshots.snapshot_id", index=True)
    network: str
    money: str = "paper"  # paper | live (test tokens on testnet, real money on mainnet)
    # created | opening | watching | final | stopped | failed
    status: str = "created"
    rules_json: Optional[dict[str, Any]] = Field(default=None, sa_column=Column(JSON))
    # Markets left out for every contestant, each {market_address, question, reason}.
    dropped_json: Optional[list[dict[str, Any]]] = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=UTCDateTime)
    started_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    opened_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)  # opening round done
    ended_at: Optional[datetime] = Field(default=None, sa_type=UTCDateTime)
    error: Optional[str] = None

    def rules(self) -> BenchmarkRules:
        # Rules stored before the search limit existed have no value for it. They ran
        # without a limit and keep doing so; they do not pick up the default of new ones.
        return BenchmarkRules.model_validate({"max_searches_per_call": None, **(self.rules_json or {})})


class BenchmarkContestant(SQLModel, table=True):
    __tablename__ = "benchmark_contestants"

    contestant_id: str = Field(primary_key=True)
    benchmark_id: str = Field(foreign_key="benchmarks.benchmark_id", index=True)
    position: int
    label: str
    model_identifier: str
    archetype: str
    # Internal agent name, unique to this benchmark, so the contestant shares no paper
    # book, journal or earlier research with anything else.
    agent_name: str
    status: str = "ok"  # ok | capped (spend cap reached) | failed
    note: Optional[str] = None


class PriceReading(SQLModel, table=True):
    """The prices of one market at one moment, read once and shown to every contestant."""

    __tablename__ = "price_readings"

    reading_id: Optional[int] = Field(default=None, primary_key=True)
    benchmark_id: str = Field(foreign_key="benchmarks.benchmark_id", index=True)
    market_address: str = Field(index=True)
    ts: datetime = Field(default_factory=_utcnow, sa_type=UTCDateTime)
    kind: str = "opening"  # opening | recheck: every contestant was asked at this reading
    spot_prices_json: Optional[list[float]] = Field(default=None, sa_column=Column(JSON))
    implied_probabilities_json: Optional[list[float]] = Field(default=None, sa_column=Column(JSON))
    # The settlement instrument's price (Yahoo / CoinGecko), fetched once per reading.
    reference_json: Optional[dict[str, Any]] = Field(default=None, sa_column=Column(JSON))


class BenchmarkForecast(SQLModel, table=True):
    """One contestant's answer about one market at one reading: its probabilities and
    what happened to its bet. Everything scoring needs is on this row."""

    __tablename__ = "benchmark_forecasts"

    forecast_id: Optional[int] = Field(default=None, primary_key=True)
    benchmark_id: str = Field(foreign_key="benchmarks.benchmark_id", index=True)
    contestant_id: str = Field(foreign_key="benchmark_contestants.contestant_id", index=True)
    market_address: str
    reading_id: Optional[int] = None
    kind: str = "opening"  # opening | recheck
    created_at: datetime = Field(default_factory=_utcnow, sa_type=UTCDateTime)
    # One probability per outcome, summing to 1. None when the contestant gave no usable
    # forecast (failed call, spend cap, unreadable reply).
    probabilities_json: Optional[list[float]] = Field(default=None, sa_column=Column(JSON))
    action: str = "none"  # buy | sell | hold | none (no answer)
    outcome_idx: Optional[int] = None
    requested_usdc: Optional[float] = None
    # filled | rejected | hold | failed (the call failed) | skipped (no call was made)
    status: str = "hold"
    reason: Optional[str] = None
    shares: float = 0.0
    fill_usdc: float = 0.0   # paid on a buy, received on a sell
    fill_price: Optional[float] = None
    reasoning: Optional[str] = None
    run_id: Optional[str] = None
    step_id: Optional[int] = None
