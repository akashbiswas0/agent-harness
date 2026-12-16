// Run with a non-UTC TZ (see `npm test`) so a naive string parsed as local would fail.
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  agoLabel,
  byPnlDesc,
  delphiMarketUrl,
  errorCollapses,
  estimateRows,
  explorerAddressUrl,
  isUserStop,
  parseTs,
  stopReason,
  usdCost,
  resultsCheckNote,
  whyItStopped,
} from "./fmt.ts";

test("offset-less timestamps are read as UTC", () => {
  const utc = Date.UTC(2026, 9, 23, 17, 0, 0);
  assert.equal(parseTs("2026-10-23T17:00:00").getTime(), utc);
  assert.equal(parseTs("2026-10-23T17:00:00.123456").getTime(), utc + 123);
  assert.equal(parseTs("2026-10-23T17:00:00+00:00").getTime(), utc);
  assert.equal(parseTs("2026-10-23T17:00:00Z").getTime(), utc);
  assert.equal(parseTs("2026-10-23T13:00:00-04:00").getTime(), utc);
});

test("byPnlDesc ranks high to low with no-P&L rows last", () => {
  const rows = [{ p: -2 }, { p: null }, { p: 5 }, { p: 0 }, { p: undefined }];
  assert.deepEqual(
    byPnlDesc(rows, (r) => r.p).map((r) => r.p),
    [5, 0, -2, null, undefined],
  );
});

test("stopReason drops the prefix that repeats the stopped badge", () => {
  assert.equal(stopReason("stopped: user requested stop"), "user requested stop");
  assert.equal(stopReason("stopped: max_buys (3) reached"), "max_buys (3) reached");
  assert.equal(stopReason("stopped: "), null);
  assert.equal(stopReason("sidecar unreachable"), null);
  assert.equal(stopReason(null), null);
  assert.ok(isUserStop("stopped: user requested stop-all (orphaned after restart)"));
  assert.ok(!isUserStop("stopped: no cooperative stop handler on this job (marked stopped)"));
});

test("usdCost never shows a non-zero cost as zero", () => {
  assert.equal(usdCost(0.000012), "$0.000012"); // usd(x, 4) gave "$0.0000" (#93)
  assert.equal(usdCost(0.00004999), "$0.000050");
  assert.equal(usdCost(0.00123), "$0.0012");
  assert.equal(usdCost(0.0099), "$0.0099");
  assert.equal(usdCost(0.01), "$0.0100");
  assert.equal(usdCost(1.23456), "$1.2346");
  assert.equal(usdCost(1e-15), "$0.000000000000"); // capped at 12 places
  assert.equal(usdCost(0), "$0");
  assert.equal(usdCost(null), "—");
  assert.equal(usdCost(undefined), "—");
});

test("agoLabel counts back from now", () => {
  const now = Date.UTC(2026, 10, 12, 12, 0, 0);
  assert.equal(agoLabel("2026-11-12T11:59:58Z", now), "just now");
  assert.equal(agoLabel("2026-11-12T11:40:00Z", now), "20m ago");
  assert.equal(agoLabel("2026-11-12T10:00:00", now), "2h ago"); // offset-less = UTC
  assert.equal(agoLabel("2026-11-09T12:00:00Z", now), "3d ago");
  assert.equal(agoLabel(null, now), "—");
});

test("estimateRows names each outcome and pairs it with the market price", () => {
  assert.deepEqual(estimateRows({ 1: 0.3, 0: 0.7 }, ["Yes", "No"], [0.62, 0.38]), [
    { label: "Yes", estimate: 0.7, market: 0.62 },
    { label: "No", estimate: 0.3, market: 0.38 },
  ]);
  // No snapshot for the market: fall back to the index, and no market price.
  assert.deepEqual(estimateRows({ 0: 0.7, 2: 0.1 }), [
    { label: "outcome 0", estimate: 0.7, market: null },
    { label: "outcome 2", estimate: 0.1, market: null },
  ]);
  assert.deepEqual(estimateRows({ 0: "high", x: 0.5 }, ["Yes"]), []);
  assert.deepEqual(estimateRows(null), []);
  assert.deepEqual(estimateRows("0.7"), []);
});

test("market and explorer links follow the run's network", () => {
  const addr = "0x" + "ab".repeat(20);
  assert.equal(
    explorerAddressUrl("testnet", addr),
    `https://gensyn-testnet.explorer.alchemy.com/address/${addr}`,
  );
  assert.equal(
    explorerAddressUrl("mainnet", addr),
    `https://explorer-gensyn-mainnet.t.conduit.xyz/address/${addr}`,
  );
  assert.equal(explorerAddressUrl("testnet", "0x1111"), null); // not an address
  assert.equal(explorerAddressUrl(null, addr), null);
  assert.equal(delphiMarketUrl("testnet", addr), `https://testnet.delphi.fyi/markets/${addr}`);
  assert.equal(delphiMarketUrl("mainnet", addr), `https://delphi.fyi/markets/${addr}`);
  assert.equal(delphiMarketUrl("testnet", addr, "https://x.test/m"), "https://x.test/m");
  assert.equal(delphiMarketUrl(undefined, addr), null);
});

test("a sentence from the server is shown whole; raw output collapses", () => {
  // The launch-blocked message from `_require_sidecar_up` (#90): about 190 characters.
  const sidecarDown =
    "The sidecar (chain connection) isn't running, so the agent can't reach the markets. " +
    'Start it first on the Live page — "Start sidecar" under Sidecar (chain access) — then launch.';
  assert.ok(sidecarDown.length > 140);
  assert.ok(!errorCollapses(sidecarDown));
  assert.ok(!errorCollapses("missing run id"));
  assert.ok(errorCollapses(`DelphiError: 502 ${JSON.stringify({ error: { message: "x".repeat(150) } })}`));
  assert.ok(errorCollapses("line one\nline two"));
  assert.ok(errorCollapses("word ".repeat(100))); // 500 characters of prose still collapses
  assert.ok(
    errorCollapses(`${"TypeError: fetch failed ".repeat(6)} at connect (node:internal/net:12:34)`),
  );
});

test("resultsCheckNote says what is new and what is still waiting", () => {
  assert.equal(
    resultsCheckNote({ checked: 2, resolved_now: 0, errors: 0 }),
    "No new results. 2 markets have closed and Delphi has not settled them yet. The dashboard asks again by itself about every 30 minutes.",
  );
  assert.equal(
    resultsCheckNote({ checked: 3, resolved_now: 2, errors: 0 }),
    "2 new results recorded. 1 market has closed and Delphi has not settled it yet. The dashboard asks again by itself about every 30 minutes.",
  );
  assert.equal(
    resultsCheckNote({ checked: 1, resolved_now: 1, errors: 0 }),
    "1 new result recorded. No closed market is waiting for a result now.",
  );
  assert.match(resultsCheckNote({ checked: 2, resolved_now: 0, errors: 1 }), /1 of them could not be read/);
  assert.match(resultsCheckNote({ checked: 0, resolved_now: 0, errors: 0 }), /^No market is waiting for a result\./);
});

test("whyItStopped says why a run ended without setting names", () => {
  assert.equal(whyItStopped("stopped: user requested stop-all (orphaned after restart)"), "You stopped this agent.");
  assert.equal(
    whyItStopped("stopped: max_buys (100) reached and book is flat"),
    "It stopped by itself: it reached its limit of 100 buys and holds nothing.",
  );
  assert.equal(
    whyItStopped("completed: max_buys (3) reached on a one-shot run"),
    "It stopped by itself: it reached its limit of 3 buys.",
  );
  assert.equal(
    whyItStopped("stopped: max_buys (5) and max_sells (2) reached"),
    "It stopped by itself: it reached its limits of 5 buys and 2 sells.",
  );
  assert.equal(
    whyItStopped("stopped: max_session_buys (50) reached"),
    "It stopped by itself: it reached its limit of 50 buys for the session.",
  );
  assert.equal(whyItStopped(null), null);
});
