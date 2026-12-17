import pytest
from pydantic import ValidationError

from harness.benchmark.client import SnapshotClient
from harness.benchmark.snapshot import SnapshotError, SnapshotRequest, generate, market_from_row
from harness.benchmark.store import BenchmarkStore
from harness.delphi.client import DelphiError
from harness.store.repository import Repository
from tests.benchmark_helpers import Sidecar, addr, market

"""Generating a snapshot: which markets get in, in what order, and that the list is fixed."""


@pytest.fixture
def store(tmp_path):
    repo = Repository.from_sqlite(str(tmp_path / "bench.db"))
    yield BenchmarkStore(repo.engine)
    repo.engine.dispose()


def _addresses(store: BenchmarkStore, snapshot_id: str) -> list[str]:
    return [m.market_address for m in store.snapshot_markets(snapshot_id)]


def test_generates_the_requested_number_in_closing_order(store):
    markets = [market(i, hours=10 + i) for i in range(1, 13)]
    sid = generate(Sidecar(markets), store, SnapshotRequest(count=6, choose_by="closes_soon"))

    snap = store.get_snapshot(sid)
    assert snap.network == "mainnet"
    assert snap.requested_count == 6 and snap.matched_count == 12
    assert _addresses(store, sid) == [addr(i) for i in range(1, 7)]  # soonest close first
    assert [m.position for m in store.snapshot_markets(sid)] == list(range(6))


def test_only_markets_inside_the_closing_window_and_not_about_to_close(store):
    markets = [
        market(1, hours=0.5),   # closes too soon to be reached by an opening round
        market(2, hours=5),
        market(3, hours=60),
        market(4, hours=100),   # beyond the 72 hour window
        market(5, hours=30, status="settled"),
    ]
    sid = generate(Sidecar(markets), store, SnapshotRequest(count=5, closes_within_hours=72))
    assert sorted(_addresses(store, sid)) == [addr(2), addr(3)]
    assert store.get_snapshot(sid).matched_count == 2


def test_decided_markets_are_skipped_unless_asked_for(store):
    markets = [market(i, hours=10 + i) for i in range(1, 6)] + [market(6, hours=20, probs=[0.97, 0.03])]
    sid = generate(Sidecar(markets), store, SnapshotRequest(count=10))
    assert addr(6) not in _addresses(store, sid)
    assert store.get_snapshot(sid).filters_json["decided_skipped"] == 1

    sid = generate(Sidecar(markets), store, SnapshotRequest(count=10, skip_decided=False))
    assert addr(6) in _addresses(store, sid)


def test_an_unpriced_market_is_retried_and_dropped_only_if_still_unpriced(store):
    markets = [market(i, hours=10 + i) for i in range(1, 7)]
    sidecar = Sidecar(markets, price_failures={addr(2): 1, addr(3): 5})
    sidecar.hide_prices(addr(2))  # one failed read, then priced
    sidecar.hide_prices(addr(3))  # never priced
    sid = generate(sidecar, store, SnapshotRequest(count=6))

    kept = _addresses(store, sid)
    assert addr(2) in kept and addr(3) not in kept
    snap = store.get_snapshot(sid)
    assert snap.matched_count == 6 and snap.unpriced_count == 1
    by_address = {m.market_address: m for m in store.snapshot_markets(sid)}
    assert by_address[addr(2)].implied_probabilities_json == [0.40, 0.60]


def test_random_choice_is_spread_across_categories_and_repeatable(store):
    # 36 sports markets and 4 each of three other categories, as on mainnet on 2026-12-10.
    markets = [market(i, category="sports", hours=5 + i * 0.5) for i in range(1, 37)]
    for j, category in enumerate(["politics", "tech", "weather"]):
        markets += [market(100 + j * 10 + k, category=category, hours=8 + k) for k in range(4)]
    req = SnapshotRequest(count=12, seed=7)

    first = generate(Sidecar(markets), store, req)
    by_category: dict[str, int] = {}
    for m in store.snapshot_markets(first):
        by_category[m.category] = by_category.get(m.category, 0) + 1
    assert by_category == {"sports": 3, "politics": 3, "tech": 3, "weather": 3}

    again = generate(Sidecar(markets), store, req)
    assert _addresses(store, again) == _addresses(store, first)  # same seed, same snapshot
    other = generate(Sidecar(markets), store, SnapshotRequest(count=12, seed=8))
    assert _addresses(store, other) != _addresses(store, first)
    assert store.get_snapshot(first).filters_json["seed"] == 7


def test_fewer_matches_than_asked_for_gives_what_matched(store):
    sid = generate(Sidecar([market(i, hours=10 + i) for i in range(1, 4)]), store, SnapshotRequest(count=40))
    snap = store.get_snapshot(sid)
    assert len(store.snapshot_markets(sid)) == 3 and snap.requested_count == 40


def test_category_filter_and_paging_past_one_page(store):
    markets = [market(i, category="sports", hours=5 + i * 0.1) for i in range(1, 121)]
    markets += [market(500 + i, category="tech", hours=6 + i) for i in range(5)]
    sid = generate(Sidecar(markets), store, SnapshotRequest(count=100, categories=["sports"]))
    rows = store.snapshot_markets(sid)
    assert len(rows) == 100 and {m.category for m in rows} == {"sports"}
    assert store.get_snapshot(sid).matched_count == 120  # more than two pages were read


def test_nothing_matching_is_an_error_not_an_empty_snapshot(store):
    with pytest.raises(SnapshotError, match="no markets to choose from"):
        generate(Sidecar([market(1, hours=500)]), store, SnapshotRequest(count=5))
    assert store.list_snapshots() == []


def test_request_bounds(store):
    with pytest.raises(ValidationError):
        SnapshotRequest(count=4)
    with pytest.raises(ValidationError):
        SnapshotRequest(count=101)
    with pytest.raises(ValidationError):
        SnapshotRequest(categories=["not-a-category"])


def test_a_market_can_be_removed_and_the_snapshot_text_is_what_contestants_see(store):
    markets = [market(i, hours=10 + i) for i in range(1, 7)]
    sid = generate(Sidecar(markets), store, SnapshotRequest(count=6, choose_by="closes_soon"))
    assert store.remove_snapshot_market(sid, addr(3).upper().replace("0X", "0x"))
    assert addr(3) not in _addresses(store, sid)
    assert not store.remove_snapshot_market(sid, addr(99))

    row = store.snapshot_markets(sid)[0]
    shown = market_from_row(row, spot_prices=[0.7, 0.3], implied_probabilities=[0.7, 0.3])
    assert shown.question == "Will event 1 happen?" and shown.implied_probabilities == [0.7, 0.3]
    assert shown.prompt_context == "Resolves Yes if event 1 happens."


def test_snapshot_client_serves_stored_markets_and_never_trades():
    m = market(1, probs=[0.25, 0.75])
    client = SnapshotClient("mainnet", [m])
    assert client.health().network == "mainnet"
    assert [x.id for x in client.list_markets()] == [addr(1)]
    assert client.get_market(addr(1).upper().replace("0X", "0x")).question == m.question
    # A quote is the reading's price times the shares: no spread, no price impact.
    assert client.quote_buy(addr(1), 0, 200).tokens_usdc == pytest.approx(50.0)
    assert client.quote_sell(addr(1), 1, 10).tokens_usdc == pytest.approx(7.5)
    with pytest.raises(DelphiError, match="not in this snapshot"):
        client.get_market(addr(2))
    with pytest.raises(DelphiError, match="read_only"):
        client.trade_buy(addr(1), 0, 1.0, 1.0)
