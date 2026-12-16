import argparse
import json
import os
import sys
from typing import Optional

from harness import settlement
from harness.config import (
    MAX_COMPETITION_RUNTIME_SECONDS,
    MAX_CONTINUOUS_RUNTIME_SECONDS,
    ConfigError,
    HarnessConfig,
    assert_continuous_session_bounds,
    assert_max_steps_bounds,
    is_live_mode,
    load_config,
)

def _print_notices(config: HarnessConfig) -> None:
    """Settings `load_config` moved inside the limits (#109): say so, on stderr."""
    for note in config.notices:
        print(f"config notice: {note}", file=sys.stderr)


def _spend_refused(config: HarnessConfig, *, continuous: bool, yes_spend: bool) -> bool:
    """Print the cost estimate (#108). True when the worst case is above the threshold
    and the user has not passed --yes-spend."""
    from harness.estimate import estimate_cost, format_estimate
    from harness.store.repository import Repository

    repo = None
    try:
        from pathlib import Path

        if Path(config.logging.sqlite_path).exists():
            repo = Repository.from_sqlite(config.logging.sqlite_path)
    except Exception:  # noqa: BLE001 — the estimate falls back to its default cost
        repo = None
    try:
        est = estimate_cost(config, continuous=continuous, repo=repo)
    except ConfigError:
        return False  # no model configured: the run itself reports that
    print(format_estimate(est))
    if est["needs_confirmation"] and not yes_spend:
        print(
            f"refusing to start: the worst case is above ${est['confirm_threshold_usd']:.0f}. "
            "Re-run with --yes-spend to confirm.",
            file=sys.stderr,
        )
        return True
    return False


EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_CONFIG = 2


# run
def _cmd_run(args: argparse.Namespace) -> int:
    from harness import runner
    from harness.delphi.client import DelphiError

    try:
        config = load_config(args.config)
        assert_max_steps_bounds(config)
    except ConfigError as e:
        print(f"config error:\n{e}", file=sys.stderr)
        return EXIT_CONFIG
    _print_notices(config)
    if _spend_refused(config, continuous=False, yes_spend=args.yes_spend):
        return EXIT_CONFIG

    try:
        result = runner.run(config)
    except runner.FundingError as e:
        print(f"funding required: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except runner.NetworkMismatchError as e:
        print(f"network mismatch: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except runner.MainnetAckError as e:
        print(f"mainnet not acknowledged: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except DelphiError as e:
        print(f"delphi sidecar error: {e}", file=sys.stderr)
        print(
            "Is the sidecar running? Start it in services/delphi-svc "
            "(see README) and retry. Try `harness doctor`.",
            file=sys.stderr,
        )
        return EXIT_RUNTIME
    except (RuntimeError, ConfigError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_RUNTIME

    print(f"run_id: {result.run_id}")
    print(f"status: {result.status}   mode: {result.mode}   trades: {result.trades}")
    if result.final_pnl_usdc is not None:
        print(f"final_pnl_usdc (unrealized): {result.final_pnl_usdc}")
    if result.export_path:
        print(f"export: {result.export_path}")
    for note in result.notes:
        print(f"  - {note}")
    print(f"\nretrieve it with:  harness trajectory {result.run_id}")
    return EXIT_OK if result.status == "completed" else EXIT_RUNTIME


# reflect (learn from settled trades)
def _cmd_reflect(args: argparse.Namespace) -> int:
    from harness import reflection, runner
    from harness.delphi.client import DelphiError

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(f"config error:\n{e}", file=sys.stderr)
        return EXIT_CONFIG

    from harness.delphi.client import HttpDelphiClient
    from harness.metrics import usage_cost
    from harness.store.repository import Repository

    if args.max_passes < 1:
        print("error: --max-passes must be at least 1", file=sys.stderr)
        return EXIT_CONFIG

    # One pass reviews at most memory.max_trades_per_reflection markets; --max-passes keeps
    # going while trades stay queued (e.g. before seeding a new agent from this one), and
    # stops at model.max_spend_usd when set.
    cap = config.model.max_spend_usd
    settled = reflected = 0
    cost = 0.0
    out = None
    seeded = capped = False
    client = HttpDelphiClient()
    repo = Repository.from_sqlite(config.logging.sqlite_path)
    try:
        for _ in range(args.max_passes):
            out = reflection.reflect(config, client=client, repo=repo)
            settled += out.settled
            reflected += out.reflected
            cost += usage_cost(out.usage) or 0.0
            if out.seed_note:
                print(out.seed_note)
                seeded = seeded or out.seed_note.startswith("memory: started from")
            if not out.reflected:
                break
            if cap is not None and cost >= cap:
                capped = True
                break
    except runner.FundingError as e:
        print(f"funding required: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except runner.NetworkMismatchError as e:
        print(f"network mismatch: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except runner.MainnetAckError as e:
        print(f"mainnet not acknowledged: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except DelphiError as e:
        print(f"delphi sidecar error: {e}", file=sys.stderr)
        print(
            "Is the sidecar running? Start it in services/delphi-svc "
            "(see README) and retry. Try `harness doctor`.",
            file=sys.stderr,
        )
        return EXIT_RUNTIME
    except (RuntimeError, ConfigError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_RUNTIME

    finally:
        client.close()
        repo.engine.dispose()

    print(f"settled: {settled} trade(s) newly resolved")
    if reflected:
        print(f"reflected: {reflected} significant trade(s) -> journal updated")
    elif out is not None and out.called_llm:
        print("reflection returned nothing usable (journal unchanged; trades stay queued)")
    elif not seeded:
        print("nothing new to learn from (journal unchanged)")
    if reflected or seeded:
        print(f"journal: {reflection.journal_path(config)}")
    if cost:
        print(f"reflection cost: ${cost:.4f}")
    repo = Repository.from_sqlite(config.logging.sqlite_path)
    _, waiting = repo.count_reflection_queue(
        config.agent.name, min_fill_usdc=config.memory.min_trade_usdc
    )
    repo.engine.dispose()
    if waiting:
        why = (
            f" (stopped at model.max_spend_usd ${cap:.2f})" if capped
            else " (raise --max-passes to drain more per call)" if out is not None and out.reflected
            else ""
        )
        print(f"still queued: {waiting} settled trade(s){why}")
    return EXIT_OK


# settle (backfill won/lost from the chain — no LLM, no funds)
def _cmd_settle(args: argparse.Namespace) -> int:
    from harness.delphi.client import DelphiError, HttpDelphiClient
    from harness.store.repository import Repository

    try:
        repo = Repository.from_sqlite(args.db, must_exist=True)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_RUNTIME

    client = HttpDelphiClient()
    try:
        result = settlement.run_pass(repo, client, force=not args.due_only, run_id=args.run_id)
    except DelphiError as e:
        print(f"delphi sidecar error: {e}", file=sys.stderr)
        print("Is the sidecar running? See README / `harness doctor`.", file=sys.stderr)
        return EXIT_RUNTIME
    finally:
        client.close()

    remaining = len(repo.get_unsettled_trades(run_id=args.run_id))
    repo.engine.dispose()
    print(
        f"checked {result.checked} market(s): "
        f"settled {result.settled_trades} trade(s) across {result.settled_markets} market(s)"
    )
    if result.pending_markets:
        print(f"  {result.pending_markets} market(s) not resolved on-chain yet")
    if result.not_due:
        print(f"  {result.not_due} market(s) skipped — next check not due yet")
    if result.errors:
        print(f"  {result.errors} market(s) unreadable (see the settlement log)")
    print(f"still unsettled: {remaining} trade(s)")
    return EXIT_OK


# redeem / liquidate (collect collateral from settled / expired positions)
def _redeemable_markets(client) -> list[str]:
    """Held markets that have resolved and aren't already redeemed/liquidated."""
    from harness.delphi.client import DelphiError

    out: list[str] = []
    seen: set[str] = set()
    for p in client.positions():
        mid = p.market_address
        if mid in seen or p.redeemed_or_liquidated:
            continue
        seen.add(mid)
        try:
            if client.get_market(mid, with_prices=False).winning_outcome_idx is not None:
                out.append(mid)
        except DelphiError:
            continue  # a read blip on one market shouldn't abort the scan
    return out


def _cmd_redeem(args: argparse.Namespace) -> int:
    from harness.delphi.client import DelphiError, HttpDelphiClient

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(f"config error:\n{e}", file=sys.stderr)
        return EXIT_CONFIG

    client = HttpDelphiClient()
    try:
        h = client.health()
        if h.network.lower() == "mainnet":
            print("\033[1;31m*** REAL MONEY — sidecar is on MAINNET ***\033[0m")
        if config.network != h.network.lower():
            print(
                f"warning: config network={config.network} but sidecar is on {h.network}",
                file=sys.stderr,
            )
        targets = [args.market] if args.market else _redeemable_markets(client)
        if not targets:
            print("nothing to redeem: no held position is in a resolved market.")
            return EXIT_OK
        for mid in targets:
            r = client.redeem(mid)
            print(
                f"redeemed {mid}: {r.shares_in:.4f} sh -> {r.tokens_out_usdc:.4f} USDC  "
                f"tx={r.transaction_hash}"
            )
    except DelphiError as e:
        print(f"delphi sidecar error: {e}", file=sys.stderr)
        print("Is the sidecar up with ALLOW_TRADES=1? Try `harness doctor`.", file=sys.stderr)
        return EXIT_RUNTIME
    finally:
        client.close()
    return EXIT_OK


def _cmd_liquidate(args: argparse.Namespace) -> int:
    from harness.delphi.client import DelphiError, HttpDelphiClient

    try:
        config = load_config(args.config)
    except ConfigError as e:
        print(f"config error:\n{e}", file=sys.stderr)
        return EXIT_CONFIG

    client = HttpDelphiClient()
    try:
        h = client.health()
        if h.network.lower() == "mainnet":
            print("\033[1;31m*** REAL MONEY — sidecar is on MAINNET ***\033[0m")
        if config.network != h.network.lower():
            print(
                f"warning: config network={config.network} but sidecar is on {h.network}",
                file=sys.stderr,
            )
        if args.outcomes:
            outcomes = [int(x) for x in args.outcomes.split(",") if x.strip() != ""]
        else:
            # Default: every outcome the wallet still holds in this market.
            outcomes = sorted(
                {p.outcome_idx for p in client.positions() if p.market_address == args.market}
            )
        if not outcomes:
            print(f"nothing to liquidate: no held outcomes in {args.market}.")
            return EXIT_OK
        r = client.liquidate(args.market, outcomes)
        print(
            f"liquidated {args.market} outcomes {outcomes}: "
            f"{r.total_tokens_out_usdc:.4f} USDC  tx={r.transaction_hash}"
        )
    except DelphiError as e:
        print(f"delphi sidecar error: {e}", file=sys.stderr)
        print("Is the sidecar up with ALLOW_TRADES=1? Try `harness doctor`.", file=sys.stderr)
        return EXIT_RUNTIME
    finally:
        client.close()
    return EXIT_OK


# watch (continuous / daemon mode)
def _watch_pid_file(args: argparse.Namespace, config: Optional[HarnessConfig]) -> "Path":
    """Resolve the PID-file path: --pid-file wins, else derive from the config's
    data dir, else the default data dir (so --stop/--status work without a config)."""
    from pathlib import Path

    from harness.daemon import default_paths

    if args.pid_file:
        return Path(args.pid_file)
    if config is not None:
        return default_paths(config)[0]
    return Path("./data/watch.pid")


def _cmd_watch(args: argparse.Namespace) -> int:
    from harness import daemon

    # --stop / --status don't need a config (they only touch the PID file).
    if args.stop:
        pid_file = _watch_pid_file(args, None)
        stopped, pid = daemon.stop(pid_file)
        print(f"watch: stopped (pid {pid})" if stopped else "watch: not running")
        return EXIT_OK
    if args.status:
        pid_file = _watch_pid_file(args, None)
        running, pid = daemon.status(pid_file)
        print(f"watch: running (pid {pid})" if running else "watch: not running")
        return EXIT_OK

    if not args.config:
        print("watch: --config is required to start a watch", file=sys.stderr)
        return EXIT_CONFIG
    try:
        config = load_config(args.config)
        limit = MAX_COMPETITION_RUNTIME_SECONDS if args.competition else MAX_CONTINUOUS_RUNTIME_SECONDS
        assert_continuous_session_bounds(
            config, max_runtime_seconds=limit, competition=args.competition
        )
    except ConfigError as e:
        print(f"config error:\n{e}", file=sys.stderr)
        return EXIT_CONFIG
    _print_notices(config)
    if args.competition:
        # A competition's agents share one budget set by its operator; the default
        # per-day cap for dashboard runs would stop it. An explicit value still applies.
        import os

        os.environ.setdefault("HARNESS_DAILY_SPEND_USD", "off")
    # The detached launch is where a person confirms the spend; the daemon body
    # (--foreground) is started by that launch, or by a fleet that checked already.
    if not args.foreground and _spend_refused(config, continuous=True, yes_spend=args.yes_spend):
        return EXIT_CONFIG

    pid_file = _watch_pid_file(args, config)

    # Default (no --foreground): launch a detached daemon and return.
    if not args.foreground:
        from pathlib import Path

        log_file = Path(args.log_file) if args.log_file else daemon.default_paths(config)[1]
        argv = daemon.foreground_argv(
            args.config, max_cycles=args.max_cycles, pid_file=pid_file, competition=args.competition
        )
        try:
            pid = daemon.start(argv, pid_file=pid_file, log_file=log_file)
        except RuntimeError as e:
            print(f"watch: {e}", file=sys.stderr)
            return EXIT_RUNTIME
        print(f"watch: started (pid {pid})")
        print(f"  logs:   {log_file}")
        print(f"  status: harness watch --status")
        print(f"  stop:   harness watch --stop")
        return EXIT_OK

    # --foreground: run the loop attached (the daemon body / systemd ExecStart).
    import signal

    from harness import runner, watcher, wallets
    from harness.delphi.client import DelphiError

    def _on_term(*_):  # SIGTERM -> clean shutdown, same path as Ctrl-C
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _on_term)

    # Pooled-wallet routing: if this agent carries a `wallet` label present in the manifest,
    # point its watcher at that wallet's dedicated sidecar 
    entry = wallets.resolve(config.wallet, wallets.load_manifest())
    base_url = entry.base_url if entry else None

    try:
        results = watcher.watch(config, max_cycles=args.max_cycles, base_url=base_url)
        print(f"watch: finished after {len(results)} evaluation(s)")
        return EXIT_OK
    except KeyboardInterrupt:
        print("watch: stopped")
        return EXIT_OK
    except runner.FundingError as e:
        print(f"funding required: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except runner.NetworkMismatchError as e:
        print(f"network mismatch: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except runner.MainnetAckError as e:
        print(f"mainnet not acknowledged: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    except DelphiError as e:
        print(f"delphi sidecar error: {e}", file=sys.stderr)
        print(
            "Is the sidecar running? Start it in services/delphi-svc "
            "(see README) and retry. Try `harness doctor`.",
            file=sys.stderr,
        )
        return EXIT_RUNTIME
    except (RuntimeError, ConfigError) as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_RUNTIME
    finally:
        # Remove only our own PID record (the launcher wrote our pid here). Don't
        # call daemon.stop() — that would SIGTERM this still-alive process.
        if daemon.read_pid(pid_file) == os.getpid():
            pid_file.unlink(missing_ok=True)


# run-batch (parallel multi-agent execution)
def _batch_paths(args: argparse.Namespace) -> tuple["Path", "Path"]:
    from pathlib import Path

    data_dir = Path(args.db).parent
    pid = Path(args.pid_file) if args.pid_file else data_dir / "batch.pid"
    log = Path(args.log_file) if args.log_file else data_dir / "batch.log"
    return pid, log


def _fleet_stop(items, db_path: str):
    """Daemon fleet stop: SIGTERM stops every agent; a per-agent stop file (written by
    the dashboard's per-agent Stop) stops only that agent."""
    import shutil
    import threading

    from harness import batch

    # Stale files from an earlier fleet would stop a relaunched agent at once.
    shutil.rmtree(batch.stop_dir(db_path), ignore_errors=True)
    stop = batch.FleetStop((cfg.agent.name for _, cfg in items), db_path)
    threading.Thread(
        target=batch.watch_stop_files, args=(stop, db_path), name="stop-files", daemon=True
    ).start()
    return stop


def _cmd_run_batch(args: argparse.Namespace) -> int:
    from harness import batch, daemon, wallets

    pid_file, log_file = _batch_paths(args)
    # Optional wallet manifest: label -> dedicated sidecar. Absent => empty =>
    # every agent uses the shared default sidecar.
    manifest = wallets.load_manifest()

    # --stop / --status only touch the PID file (manage the continuous fleet).
    if args.stop:
        stopped, pid = daemon.stop(pid_file)
        print(f"run-batch: stopped fleet (pid {pid})" if stopped else "run-batch: not running")
        return EXIT_OK
    if args.status:
        running, pid = daemon.status(pid_file)
        print(f"run-batch: running (pid {pid})" if running else "run-batch: not running")
        return EXIT_OK

    if not args.configs and not args.configs_dir:
        print("run-batch: --configs-dir or --config is required", file=sys.stderr)
        return EXIT_CONFIG

    # Load + validate the fleet and resolve its live/paper selection up front.
    # Explicit --config paths (a chosen subset) take precedence over --configs-dir.
    try:
        if args.configs:
            from pathlib import Path

            items = [(Path(p).stem, load_config(p)) for p in args.configs]
        else:
            items = batch.load_fleet(args.configs_dir)
        batch.resolve_modes(items, all_paper=args.all_paper, live=args.live, manifest=manifest)
    except (batch.BatchError, wallets.WalletManifestError) as e:
        print(f"run-batch: {e}", file=sys.stderr)
        return EXIT_CONFIG
    except ConfigError as e:
        print(f"config error:\n{e}", file=sys.stderr)
        return EXIT_CONFIG

    live = [label for label, cfg in items if is_live_mode(cfg.mode)]
    live_desc = ", ".join(live) if live else "(none — all paper)"
    fleet_desc = ", ".join(f"{label}[{cfg.scaffold.archetype}/{cfg.mode}]" for label, cfg in items)

    if args.watch:
        try:
            for _, cfg in items:
                assert_continuous_session_bounds(cfg)
        except ConfigError as e:
            print(f"config error:\n{e}", file=sys.stderr)
            return EXIT_CONFIG

    # The fleet source, forwarded verbatim when a daemon re-spawns its --foreground body:
    # the chosen subset of paths if given, else the whole directory.
    if args.configs:
        source_args = [a for p in args.configs for a in ("--config", p)]
    else:
        source_args = ["--configs-dir", args.configs_dir]

    def _detach_argv(mode_flag: str) -> list[str]:
        argv = [
            sys.executable, "-m", "harness.cli", "run-batch", mode_flag, "--foreground",
            *source_args, "--db", args.db, "--pid-file", str(pid_file),
        ]
        if args.all_paper:
            argv.append("--all-paper")
        if args.live is not None:
            live_names = [args.live] if isinstance(args.live, str) else args.live
            for live_name in live_names:
                argv += ["--live", live_name]
        if args.max_cycles is not None:
            argv += ["--max-cycles", str(args.max_cycles)]
        return argv

    # Continuous fleet: one daemon, one watcher thread per agent.
    if args.watch:
        if not args.foreground:
            try:
                pid = daemon.start(_detach_argv("--watch"), pid_file=pid_file, log_file=log_file)
            except RuntimeError as e:
                print(f"run-batch: {e}", file=sys.stderr)
                return EXIT_RUNTIME
            print(f"run-batch: started fleet (pid {pid}); {fleet_desc}")
            print(f"  live:   {live_desc}")
            print(f"  logs:   {log_file}")
            print(f"  status: harness run-batch --status")
            print(f"  stop:   harness run-batch --stop")
            return EXIT_OK

        # --foreground: the daemon body / systemd ExecStart.
        import signal
        from pathlib import Path

        # Record that THIS continuous daemon includes a live trader, so the dashboard's
        # sidecar network-swap guard (_live_watch_active reads this `batch.live` marker)
        # also covers fleets launched from the CLI — not just dashboard-launched ones.
        live_marker = Path(args.db).parent / "batch.live"
        if live:
            live_marker.write_text("1")

        stop_event = _fleet_stop(items, args.db)
        signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
        print(f"run-batch: continuous fleet up; {fleet_desc}; live={live_desc}", flush=True)
        try:
            batch.run_batch_watch(
                items, db_path=args.db, stop_event=stop_event, max_cycles=args.max_cycles,
                manifest=manifest,
            )
            return EXIT_OK
        except KeyboardInterrupt:
            stop_event.set()
            print("run-batch: stopping fleet")
            return EXIT_OK
        finally:
            if live:
                live_marker.unlink(missing_ok=True)
            if daemon.read_pid(pid_file) == os.getpid():
                pid_file.unlink(missing_ok=True)

    # Background fleet: run once, but detached (survives the launching shell), then exit.
    if args.background:
        if not args.foreground:
            try:
                pid = daemon.start(_detach_argv("--background"), pid_file=pid_file, log_file=log_file)
            except RuntimeError as e:
                print(f"run-batch: {e}", file=sys.stderr)
                return EXIT_RUNTIME
            print(f"run-batch: started background fleet (pid {pid}); {fleet_desc}")
            print(f"  live:   {live_desc}")
            print(f"  logs:   {log_file}")
            print(f"  status: harness run-batch --status")
            print(f"  stop:   harness run-batch --stop")
            return EXIT_OK

        # --foreground: the detached one-shot body. Mirrors the watch daemon's marker/PID
        # bookkeeping so the dashboard's live-swap guard and Stop button work the same way.
        import signal
        from pathlib import Path

        live_marker = Path(args.db).parent / "batch.live"
        if live:
            live_marker.write_text("1")
        # SIGTERM (dashboard Stop) -> cooperative stop, so each run finalizes its own row
        # instead of the process dying with them still marked `running`.
        stop_event = _fleet_stop(items, args.db)
        signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
        print(f"run-batch: background fleet up; {fleet_desc}; live={live_desc}", flush=True)
        try:
            results = batch.run_batch(
                items, db_path=args.db, max_workers=args.max_workers, manifest=manifest,
                stop_event=stop_event,
            )
            for r in results:
                if r.error:
                    print(f"  {r.label}: error: {r.error}", flush=True)
            return EXIT_OK if all(r.status == "completed" for r in results) else EXIT_RUNTIME
        finally:
            if live:
                live_marker.unlink(missing_ok=True)
            if daemon.read_pid(pid_file) == os.getpid():
                pid_file.unlink(missing_ok=True)

    # One-shot fleet: each agent runs once, in parallel.
    print(
        f"run-batch: launching {len(items)} agent(s) in parallel; live={live_desc}",
        flush=True,
    )
    results = batch.run_batch(
        items, db_path=args.db, max_workers=args.max_workers, manifest=manifest
    )
    print(f"\nfleet results (db={args.db}):")
    for r in results:
        tag = "  <- LIVE" if is_live_mode(r.mode) else ""
        print(
            f"  {r.label:16s} {r.archetype:22s} {r.mode:7s} {r.status:9s} "
            f"trades={r.trades} run_id={r.run_id or '-'}{tag}"
        )
        if r.error:
            print(f"      error: {r.error}")
    print(f"\ncompare them with:  harness report --by-config --db {args.db}")
    return EXIT_OK if all(r.status == "completed" for r in results) else EXIT_RUNTIME


# leaderboard-daemon (settle + mark loop) — detachable bundle
def _cmd_leaderboard_daemon(args: argparse.Namespace) -> int:
    from pathlib import Path

    from harness import daemon

    pid_file, default_log = daemon.data_dir_paths(Path(args.db).parent, "leaderboard")
    if args.pid_file:
        pid_file = Path(args.pid_file)

    if args.stop:
        stopped, pid = daemon.stop(pid_file)
        print(f"leaderboard-daemon: stopped (pid {pid})" if stopped else "leaderboard-daemon: not running")
        return EXIT_OK
    if args.status:
        running, pid = daemon.status(pid_file)
        print(f"leaderboard-daemon: running (pid {pid})" if running else "leaderboard-daemon: not running")
        return EXIT_OK

    # Default (no --foreground): launch detached and return.
    if not args.foreground:
        log_file = Path(args.log_file) if args.log_file else default_log
        argv = [
            sys.executable, "-m", "harness.cli", "leaderboard-daemon", "--foreground",
            "--db", args.db, "--interval", str(args.interval), "--pid-file", str(pid_file),
        ]
        if args.sidecar_url:
            argv += ["--sidecar-url", args.sidecar_url]
        if args.max_cycles is not None:
            argv += ["--max-cycles", str(args.max_cycles)]
        try:
            pid = daemon.start(argv, pid_file=pid_file, log_file=log_file, label="leaderboard-daemon")
        except RuntimeError as e:
            print(f"leaderboard-daemon: {e}", file=sys.stderr)
            return EXIT_RUNTIME
        print(f"leaderboard-daemon: started (pid {pid})")
        print(f"  logs:   {log_file}")
        print(f"  status: harness leaderboard-daemon --status --db {args.db}")
        print(f"  stop:   harness leaderboard-daemon --stop --db {args.db}")
        return EXIT_OK

    # --foreground: run the settle+mark loop attached (daemon body / systemd ExecStart).
    import signal
    import threading

    from harness.delphi.client import HttpDelphiClient
    from harness.leaderboard import daemon as lb_daemon
    from harness.store.repository import Repository

    stop_event = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())

    repo = Repository.from_sqlite(args.db)
    client = HttpDelphiClient(base_url=args.sidecar_url)  # any read-only sidecar; reads are wallet-agnostic
    print(f"leaderboard-daemon: up (db={args.db}, interval={args.interval}s)", flush=True)
    try:
        n = lb_daemon.run_loop(
            repo=repo, client=client, interval_s=args.interval,
            max_cycles=args.max_cycles, stop_event=stop_event,
        )
        print(f"leaderboard-daemon: finished after {n} cycle(s)")
        return EXIT_OK
    except KeyboardInterrupt:
        print("leaderboard-daemon: stopped")
        return EXIT_OK
    finally:
        client.close()
        if daemon.read_pid(pid_file) == os.getpid():
            pid_file.unlink(missing_ok=True)


# report (retrieval by config)
def _cmd_report(args: argparse.Namespace) -> int:
    from harness.aggregation import summarize_by_config
    from harness.store.repository import Repository

    try:
        repo = Repository.from_sqlite(args.db, must_exist=True)
    except FileNotFoundError:
        print(f"database not found: {args.db}", file=sys.stderr)
        return EXIT_RUNTIME

    summaries = summarize_by_config(repo)
    if not summaries:
        print(f"no runs in {args.db}")
        return EXIT_OK

    print(f"report by config ({len(summaries)} config(s), db={args.db}):\n")
    for s in summaries:
        win_rate = (
            f"{s.won_trades}/{s.settled_trades} ({s.win_rate * 100:.0f}%)"
            if s.settled_trades
            else "n/a"
        )
        print(f"- {s.agent_name}  [{s.archetype}]  mode={s.mode}")
        print(
            f"    config_hash={s.config_hash[:12]}…  runs={s.runs}  trades={s.total_trades}  "
            f"win_rate={win_rate}  last_pnl_usdc={s.last_pnl_usdc}"
        )
    return EXIT_OK


# trajectory
def _short_addr(addr: str) -> str:
    """Abbreviate a 0x address for display, e.g. 0x108fd3…8fba8."""
    return f"{addr[:8]}…{addr[-5:]}" if addr and len(addr) > 13 else addr


def _cmd_trajectory(args: argparse.Namespace) -> int:
    from harness.store.repository import Repository

    try:
        repo = Repository.from_sqlite(args.db, must_exist=True)
    except FileNotFoundError:
        print(f"database not found: {args.db}", file=sys.stderr)
        return EXIT_RUNTIME
    try:
        traj = repo.get_trajectory(args.run_id)
    except KeyError:
        print(f"no such run: {args.run_id} (db={args.db})", file=sys.stderr)
        return EXIT_RUNTIME

    if args.json:
        print(json.dumps(traj, indent=2))
        return EXIT_OK

    run = traj["run"]
    print(f"run_id: {run['run_id']}")
    print(f"agent: {run['agent_name']}   archetype: {run['archetype']}")
    print(f"model: {run['model_identifier']}   network: {run['network']}   mode: {run['mode']}")
    print(f"status: {run['status']}   started: {run['started_at']}   ended: {run['ended_at']}")
    print(f"wallet: {run['wallet_address']}   config_hash: {run['config_hash']}")
    print(f"final_pnl_usdc: {run['final_pnl_usdc']}   tags: {run['tags_json']}")
    print(f"\nsteps ({len(traj['steps'])}):")
    for st in traj["steps"]:
        res = st.get("action_result_json") or {}
        tx = st.get("tx_hash")
        print(
            f"  [{st['step_idx']}] {st['action_type']:5s} "
            f"-> {res.get('status', '')}"
            + (f"  fill_usdc={res.get('fill_usdc')}" if res.get("fill_usdc") else "")
            + (f"  tx={tx}" if tx else "")
            + (f"  latency={st.get('latency_ms')}ms" if st.get("latency_ms") else "")
        )
    print(f"\ntrades ({len(traj['trades'])}):")
    for t in traj["trades"]:
        question = t.get("market_question")
        label = t.get("outcome_label")
        # Name the market when metadata is present; fall back to the address.
        name = f'"{question}"' if question else _short_addr(t["market_address"])
        outcome = f"outcome {t['outcome_idx']}" + (f' "{label}"' if label else "")
        print(f"  #{t['trade_id']} {t['side']} {t['shares']} sh  {name}  ->  {outcome}")
        print(
            f"       fill={t['fill_usdc']} status={t['status']} "
            f"simulated={t['simulated']}  market={_short_addr(t['market_address'])} "
            f"tx={t['tx_hash']}"
        )
        if t.get("market_url"):
            print(f"       {t['market_url']}")
    return EXIT_OK


# export
def _cmd_export(args: argparse.Namespace) -> int:
    from harness.store.repository import Repository

    try:
        repo = Repository.from_sqlite(args.db, must_exist=True)
    except FileNotFoundError:
        print(f"database not found: {args.db}", file=sys.stderr)
        return EXIT_RUNTIME
    try:
        out = repo.export_jsonl(args.run_id, args.out)
    except KeyError:
        print(f"no such run: {args.run_id} (db={args.db})", file=sys.stderr)
        return EXIT_RUNTIME
    print(f"wrote {out}")
    return EXIT_OK


# doctor
def _present(name: str) -> str:
    return "set" if os.environ.get(name) else "MISSING"


def _cmd_doctor(args: argparse.Namespace) -> int:
    config: Optional[HarnessConfig] = None
    if args.config:
        try:
            config = load_config(args.config)
        except ConfigError as e:
            print(f"config error:\n{e}", file=sys.stderr)
            return EXIT_CONFIG

    api_key_env = config.model.api_key_env if config else "OPENROUTER_API_KEY"

    from harness.delphi.preflight import sdk_status

    sdk = sdk_status(use_cache=False)
    print("== Delphi SDK ==")
    print(f"  {'WARNING: ' if sdk.behind else ''}{sdk.detail}")
    print()
    print("== harness env (Python harness reads only LLM vars) ==")
    print(f"  {api_key_env}: {_present(api_key_env)}")
    print(f"  OPENROUTER_MODEL: {_present('OPENROUTER_MODEL')}")
    if config and config.model.model_identifier:
        print(f"  model pinned in config: {config.model.model_identifier}")

    # Fleet: one health/funding check per wallet in the manifest. Each agent's
    # config (matched by `wallet` label, when --configs-dir is given) enables its
    # mainnet_ack / funding advisories.
    if getattr(args, "fleet", False):
        from harness import wallets

        try:
            manifest = wallets.load_manifest()
        except wallets.WalletManifestError as e:
            print(f"doctor --fleet: {e}", file=sys.stderr)
            return EXIT_CONFIG
        if not manifest:
            print(
                "\ndoctor --fleet: no wallet manifest (configs/wallets.yaml or $WALLET_MANIFEST).",
                file=sys.stderr,
            )
            return EXIT_CONFIG
        cfg_by_wallet: dict[str, HarnessConfig] = {}
        if args.configs_dir:
            from harness import batch

            try:
                for _, cfg in batch.load_fleet(args.configs_dir):
                    if cfg.wallet:
                        cfg_by_wallet[cfg.wallet] = cfg
            except batch.BatchError as e:
                print(f"doctor --fleet: {e}", file=sys.stderr)
                return EXIT_CONFIG
        all_ok = True
        for label, entry in manifest.items():
            print(f"\n== wallet '{label}' -> {entry.base_url} ({entry.network}) ==")
            all_ok = _doctor_check_sidecar(entry.base_url, config=cfg_by_wallet.get(label)) and all_ok
        print(f"\ndoctor --fleet: {'all wallets ready' if all_ok else 'NOT ready — see issues above'}")
        return EXIT_OK if all_ok else EXIT_RUNTIME

    print("\n== sidecar (reads its own Delphi/chain vars) ==")
    ok = _doctor_check_sidecar(config=config)
    print(f"\ndoctor: {'ready' if ok else 'NOT ready — see issues above'}")
    return EXIT_OK if ok else EXIT_RUNTIME


def _doctor_check_sidecar(base_url: Optional[str] = None, *, config: Optional[HarnessConfig] = None) -> bool:
    """Probe one sidecar's health + (when a config is given) its funding / mainnet
    readiness. Returns True if ready. Shared by single-wallet and `--fleet` doctor."""
    from harness.delphi.client import DelphiError, HttpDelphiClient
    from harness.runner import MAINNET_WARN_USDC

    mode = config.mode if config else "(no config)"
    client = HttpDelphiClient(base_url=base_url)
    ok = True
    try:
        h = client.health()
        print(f"  /health: OK  network={h.network}")
        if h.network.lower() == "mainnet":
            # Unmissable: every read on this sidecar is against real-money contracts.
            print("  \033[1;31m*** REAL MONEY — sidecar is on MAINNET ***\033[0m")
        print(f"  wallet: {h.wallet_address}")
        print(f"  balances: eth={h.eth}  token(USDC)={h.token}")
        if is_live_mode(mode) and (h.eth <= 0 or h.token <= 0):
            ok = False
            print("  ! live mode needs funding: eth and token must both be > 0")
            print("    fund USDC + ETH for gas; see README/funding.md.")
        if (
            config
            and config.network == "mainnet"
            and is_live_mode(config.mode)
            and config.risk.max_trade_usdc > MAINNET_WARN_USDC
        ):
            print(
                f"  ! advisory: mainnet live max_trade_usdc={config.risk.max_trade_usdc} "
                f"(> {MAINNET_WARN_USDC}) — real money at risk."
            )
        if config and config.network == "mainnet" and is_live_mode(config.mode):
            if not config.mainnet_ack:
                ok = False
                print("  ! mainnet live config needs `mainnet_ack: true` to run.")
            if h.network.lower() == "mainnet" and not os.environ.get("ALLOW_MAINNET"):
                ok = False
                print("  ! sidecar will 403 mainnet trades: set ALLOW_MAINNET=1 to permit them.")
    except DelphiError as e:
        ok = False
        print(f"  /health: UNREACHABLE ({e})")
        print(f"  start the sidecar (services/delphi-svc) on SERVICE_PORT "
              f"(default 8787); see README.")
    finally:
        client.close()
    return ok


# dashboard
def _cmd_dashboard(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from harness.api.app import create_app
    except ModuleNotFoundError as e:
        print(
            f"dashboard requires the 'dashboard' extra (fastapi + uvicorn): {e}",
            file=sys.stderr,
        )
        print("install it with:  uv sync --extra dashboard", file=sys.stderr)
        return EXIT_RUNTIME

    enable_settle = None
    if getattr(args, "settle_poll_seconds", None) is not None:
        if args.settle_poll_seconds <= 0:
            enable_settle = False
        else:
            os.environ["DASHBOARD_SETTLE_INTERVAL_S"] = str(args.settle_poll_seconds)
    app = create_app(
        db_path=args.db,
        configs_dir=args.configs_dir,
        enable_settle_loop=enable_settle,
    )
    print(
        f"dashboard: http://{args.host}:{args.port}  "
        f"(db={args.db}, configs={args.configs_dir})"
    )
    from harness.delphi.preflight import sdk_status

    sdk = sdk_status()
    if sdk.behind:
        print(f"WARNING: {sdk.detail}", file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return EXIT_OK


# leaderboard-serve (guided local competition host) — detachable bundle
def _cmd_leaderboard_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from harness.leaderboard.app import create_leaderboard_app
    except ModuleNotFoundError as e:
        print(
            f"leaderboard-serve requires the 'dashboard' extra (fastapi + uvicorn): {e}",
            file=sys.stderr,
        )
        print("install it with:  uv sync --extra dashboard", file=sys.stderr)
        return EXIT_RUNTIME

    app = create_leaderboard_app(db_path=args.db, configs_dir=args.configs_dir)
    print(
        f"leaderboard: http://{args.host}:{args.port}  "
        f"(db={args.db}, guided local competition host)"
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="harness", description="Gensyn Delphi agent harness.")
    sub = p.add_subparsers(dest="command", required=True)

    pr = sub.add_parser("run", help="validate a config and run the agent loop")
    pr.add_argument("--config", required=True, help="path to a YAML config")
    pr.add_argument(
        "--yes-spend", action="store_true", dest="yes_spend",
        help="confirm a worst-case model spend above the confirmation threshold",
    )
    pr.set_defaults(func=_cmd_run)

    pw = sub.add_parser(
        "watch", help="run the agent continuously (daemon); wake on price move or timer"
    )
    pw.add_argument("--config", help="path to a YAML config (required to start)")
    pw.add_argument(
        "--foreground", action="store_true", help="run attached (used by the daemon / systemd)"
    )
    pw.add_argument("--stop", action="store_true", help="stop the running watch daemon")
    pw.add_argument("--status", action="store_true", help="report whether a watch daemon is running")
    pw.add_argument(
        "--max-cycles", type=int, default=None, dest="max_cycles",
        help="stop after N evaluations (default: run forever)",
    )
    pw.add_argument("--pid-file", default=None, dest="pid_file", help="override the PID-file path")
    pw.add_argument("--log-file", default=None, dest="log_file", help="override the log-file path")
    # Set only by the competition router's daemons: allows a runtime up to 60 days, not 24h.
    pw.add_argument("--competition", action="store_true", help=argparse.SUPPRESS)
    pw.add_argument(
        "--yes-spend", action="store_true", dest="yes_spend",
        help="confirm a worst-case model spend above the confirmation threshold",
    )
    pw.set_defaults(func=_cmd_watch)

    prf = sub.add_parser(
        "reflect", help="settle past trades (won/lost) and curate the agent's learning journal"
    )
    prf.add_argument("--config", required=True, help="path to a YAML config")
    prf.add_argument(
        "--max-passes", type=int, default=1, dest="max_passes",
        help="reflection passes to run while settled trades are still queued (default 1)",
    )
    prf.set_defaults(func=_cmd_reflect)

    pst = sub.add_parser(
        "settle",
        help="backfill won/lost from the chain for resolved markets (no LLM, no funds moved)",
    )
    pst.add_argument(
        "--db", default="./data/batch.db", help="trajectory DB to update (default data/batch.db)"
    )
    pst.add_argument("--run-id", dest="run_id", default=None, help="only settle this run's trades")
    pst.add_argument(
        "--due-only", action="store_true", dest="due_only",
        help="respect each market's poll schedule (what the dashboard does) instead of checking all",
    )
    pst.set_defaults(func=_cmd_settle)

    prd = sub.add_parser(
        "redeem",
        help="claim collateral from resolved winning positions (real on-chain tx; needs ALLOW_TRADES=1)",
    )
    prd.add_argument("--config", required=True, help="path to a YAML config")
    prd.add_argument(
        "--market", default=None,
        help="market address to redeem; omit to redeem all held positions in resolved markets",
    )
    prd.set_defaults(func=_cmd_redeem)

    pl = sub.add_parser(
        "liquidate",
        help="reclaim collateral from an expired market (real on-chain tx; needs ALLOW_TRADES=1)",
    )
    pl.add_argument("--config", required=True, help="path to a YAML config")
    pl.add_argument("--market", required=True, help="expired market address to liquidate")
    pl.add_argument(
        "--outcomes", default=None,
        help="comma-separated outcome indices (e.g. 0,1); omit to use all outcomes you hold",
    )
    pl.set_defaults(func=_cmd_liquidate)

    pb = sub.add_parser(
        "run-batch",
        help="run a fleet of configs in parallel (multiple agents may trade live)",
    )
    pb.add_argument("--configs-dir", dest="configs_dir", help="dir of YAML configs (the fleet)")
    pb.add_argument(
        "--config", action="append", dest="configs", default=None,
        help="explicit config path (repeatable); overrides --configs-dir to run a chosen subset",
    )
    pb.add_argument("--db", default="./data/batch.db", help="shared trajectory DB (default data/batch.db)")
    pb.add_argument(
        "--all-paper", action="store_true", dest="all_paper",
        help="force every agent to paper mode (cautious: nobody trades live)",
    )
    pb.add_argument(
        "--live", action="append", default=None,
        help="config (filename stem) that trades live; repeat for multiple agents; all others paper",
    )
    pb.add_argument(
        "--max-workers", type=int, default=None, dest="max_workers",
        help="one-shot thread-pool size (default min(N, 8))",
    )
    pb.add_argument("--watch", action="store_true", help="run the fleet continuously (one daemon)")
    pb.add_argument(
        "--background", action="store_true",
        help="run the fleet once as a detached daemon (survives the launching shell), then exit",
    )
    pb.add_argument(
        "--foreground", action="store_true", help="run the fleet attached (daemon body / systemd)"
    )
    pb.add_argument("--stop", action="store_true", help="stop the running continuous fleet")
    pb.add_argument("--status", action="store_true", help="report whether a continuous fleet is running")
    pb.add_argument(
        "--max-cycles", type=int, default=None, dest="max_cycles",
        help="continuous mode: stop each watcher after N evaluations",
    )
    pb.add_argument("--pid-file", default=None, dest="pid_file", help="override the PID-file path")
    pb.add_argument("--log-file", default=None, dest="log_file", help="override the log-file path")
    pb.set_defaults(func=_cmd_run_batch)

    plbd = sub.add_parser(
        "leaderboard-daemon",
        help="Settle resolved markets + mark portfolios on a timer (keeps the leaderboard live)",
    )
    plbd.add_argument("--db", default="./data/leaderboard.db", help="competition DB (default data/leaderboard.db)")
    plbd.add_argument(
        "--interval", type=float, default=60.0, help="seconds between settle+mark passes (default 60)"
    )
    plbd.add_argument(
        "--sidecar-url", default=None, dest="sidecar_url",
        help="read-only sidecar base_url for market reads (default SERVICE_PORT); reads are wallet-agnostic",
    )
    plbd.add_argument("--foreground", action="store_true", help="run the loop attached (daemon body / systemd)")
    plbd.add_argument("--stop", action="store_true", help="stop the running daemon")
    plbd.add_argument("--status", action="store_true", help="report whether the daemon is running")
    plbd.add_argument(
        "--max-cycles", type=int, default=None, dest="max_cycles",
        help="stop after N settle+mark passes (default: forever)",
    )
    plbd.add_argument("--pid-file", default=None, dest="pid_file", help="override the PID-file path")
    plbd.add_argument("--log-file", default=None, dest="log_file", help="override the log-file path")
    plbd.set_defaults(func=_cmd_leaderboard_daemon)

    prp = sub.add_parser("report", help="summarize stored runs grouped by config")
    prp.add_argument(
        "--by-config", action="store_true", dest="by_config",
        help="group results by config (the default view)",
    )
    prp.add_argument("--db", default="./data/batch.db", help="sqlite path (default data/batch.db)")
    prp.set_defaults(func=_cmd_report)

    pt = sub.add_parser("trajectory", help="print a stored trajectory")
    pt.add_argument("run_id")
    pt.add_argument("--db", default="./data/harness.db", help="sqlite path")
    pt.add_argument("--json", action="store_true", help="emit full JSON")
    pt.set_defaults(func=_cmd_trajectory)

    pe = sub.add_parser("export", help="export a trajectory to JSONL")
    pe.add_argument("--run-id", required=True, dest="run_id")
    pe.add_argument("--out", required=True)
    pe.add_argument("--db", default="./data/harness.db", help="sqlite path")
    pe.set_defaults(func=_cmd_export)

    pd = sub.add_parser("doctor", help="check env + sidecar health before a run")
    pd.add_argument("--config", default=None, help="optional config for mode/api-key context")
    pd.add_argument(
        "--fleet", action="store_true",
        help="Check every wallet in the manifest (configs/wallets.yaml) instead of one sidecar",
    )
    pd.add_argument(
        "--configs-dir", default=None,
        help="with --fleet: match each wallet to its agent config for funding/mainnet advisories",
    )
    pd.set_defaults(func=_cmd_doctor)

    pdash = sub.add_parser(
        "dashboard", help="serve the internal dashboard (FastAPI JSON API + React UI)"
    )
    pdash.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    pdash.add_argument("--port", type=int, default=8000, help="bind port (default 8000)")
    pdash.add_argument(
        "--db", default="./data/batch.db", help="trajectory DB to read/write (default data/batch.db)"
    )
    pdash.add_argument(
        "--configs-dir", dest="configs_dir", default="./configs/ui",
        help="UI config library dir (default configs/ui)",
    )
    pdash.add_argument(
        "--settle-poll-seconds", dest="settle_poll_seconds", type=float, default=None,
        help="settle-loop interval in seconds (0 disables; default 60 or DASHBOARD_SETTLE_INTERVAL_S)",
    )
    pdash.set_defaults(func=_cmd_dashboard)

    plbs = sub.add_parser(
        "leaderboard-serve",
        help="Serve the guided local competition host (credentials wizard + roster builder + board)",
    )
    plbs.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    plbs.add_argument("--port", type=int, default=8100, help="bind port (default 8100)")
    plbs.add_argument(
        "--db", default="./data/leaderboard.db",
        help="competition DB (default data/leaderboard.db)",
    )
    plbs.add_argument(
        "--configs-dir", dest="configs_dir", default="./configs/leaderboard",
        help="roster dir (default configs/leaderboard)",
    )
    plbs.set_defaults(func=_cmd_leaderboard_serve)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
