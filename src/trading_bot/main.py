"""Command line entry point: `python -m trading_bot --help`."""

from __future__ import annotations

import argparse
import importlib.util
import logging
import os
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from .broker import BrokerError, MockBroker
from .config import DEFAULT_CONFIG, PROJECT_ROOT, ConfigError, Settings, load_settings
from .engine import TradingEngine
from .market_data import SCENARIOS, build_scenario
from .paper import run_paper
from .postgres_storage import DB_URL_VARIABLE, PostgresStorage, database_url_from_env
from .reporting import session_report
from .scheduler import (
    ET,
    CalendarError,
    SessionPlan,
    SimulatedClock,
    StaticNyseCalendar,
    SystemClock,
    adjacent_session,
)
from .storage import SQLiteStorage, SqlStorage, StorageError

DEFAULT_SIM_DATE = date(2026, 6, 16)


def open_storage(settings: Settings, strategy_id: str) -> SqlStorage:
    """Open the configured database. Never falls back to the other one."""
    if settings.storage.backend == "supabase":
        return PostgresStorage(database_url_from_env(), strategy_id)
    return SQLiteStorage(settings.storage.sqlite_path, strategy_id)


def simulate(settings: Settings, scenario: str, day: date) -> int:
    settings = replace(settings, mode="dry_run")  # never touches Alpaca
    calendar = StaticNyseCalendar()
    session = calendar.session(day)
    if session is None:
        print(f"{day}: the exchange is closed; nothing to do.")
        return 0

    interval = timedelta(minutes=settings.strategy.bar_minutes)
    warmup = max(settings.strategy.lookback_bars + 1, settings.strategy.ma_filter_bars)
    previous = adjacent_session(calendar, day, -1)
    data = build_scenario(scenario, settings.watchlist, previous, session, interval, warmup)
    plan = SessionPlan.build(session, settings.risk.no_entry_last_minutes)
    clock = SimulatedClock(plan.startup)
    broker = MockBroker(data, clock, settings.broker.mock_slippage_bps)

    # Each simulation gets its own ledger, so runs never affect one another.
    run_id = uuid.uuid4().hex
    strategy_id = f"{settings.strategy.id}:sim:{run_id}"
    storage = open_storage(settings, strategy_id)
    engine = TradingEngine(
        settings, session, clock, calendar, data, broker, storage, strategy_id, run_id
    )
    status = "FAILED"
    try:
        engine.startup()
        try:
            now = session.open
            while now < session.close:
                now += interval
                clock.set(now)
                broker.advance(now)
                if now >= session.close:
                    broker.expire_day_orders()
                engine.step()
            status = "COMPLETED"
        except KeyboardInterrupt:
            status = "INTERRUPTED"
        engine.shutdown(status)
        print(session_report(engine))
    except StorageError:
        held = ", ".join(f"{p.qty} {s}" for s, p in engine.ledger.positions.items())
        print(f"Session aborted. Last known open positions: {held or 'none'}", file=sys.stderr)
        raise
    finally:
        storage.close()
    return 0 if status == "COMPLETED" else 130


def check_database(settings: Settings) -> int:
    """Read-only check of the live connection, privileges and RLS."""
    if settings.storage.backend != "supabase":
        print("storage.backend is sqlite; there is no Supabase connection to check.")
        return 0
    storage = PostgresStorage(database_url_from_env(), "db-check")
    try:
        report = storage.security_report()
    finally:
        storage.close()
    print("Connected to the database.")
    for description, passed in report:
        print(f"  {'PASS' if passed else 'FAIL'}  {description}")
    return 0 if all(passed for _, passed in report) else 1


def backtest(settings: Settings, args: argparse.Namespace) -> int:
    # Imported here because pandas is slow to load and only backtests need it.
    from .backtest import history, learn, plan, report, rotation, tiingo

    if args.period == "final" and not args.final_exam:
        raise ConfigError("the final period may be used once; add --final-exam if you are ready")
    if args.period == "earlier" and args.action == "run":
        raise ConfigError("the earlier period has daily prices only; use 'backtest rotation'")
    if args.action == "download" and args.period == "earlier":
        symbols = [*plan.GROUPS[plan.ROTATION_GROUP], plan.BENCHMARK]
        tiingo.download(symbols)
        print(tiingo.check(symbols))
    elif args.action == "download":
        symbols = dict.fromkeys([s for g in plan.GROUPS.values() for s in g] + [plan.BENCHMARK])
        history.download(list(symbols), *plan.PERIODS[args.period])
    elif args.action in ("uptrend", "learn") and args.period != "develop":
        raise ConfigError(f"the {args.action} test is only approved for the develop period")
    elif args.action == "learn":
        print(learn.run(settings, report.RESULTS))
    elif args.action == "uptrend":
        print(report.run(settings, args.period, plan.UPTREND_GROUP, uptrend=True))
    elif args.action == "rotation":
        print(rotation.run(settings, args.period))
    else:
        print(report.run(settings, args.period, args.group))
    return 0


def shadow(settings: Settings, action: str) -> int:
    from .backtest import shadow as practice

    if action == "start":
        for trial in practice.TRIALS:
            print(practice.start(trial))
        print("Preparing prices and lessons. The first time takes several minutes.", flush=True)
    if action == "status":
        on = [practice.report(settings, t) for t in practice.TRIALS if practice.is_on(t)]
        print("\n".join(on) or "Shadow mode is off; run 'shadow start' first.")
    else:
        print(practice.update_all(settings))
    return 0


def scan(settings: Settings) -> int:
    from . import scanner

    print("Checking every stock at Alpaca. This takes a few minutes.", flush=True)
    print(scanner.run(settings))
    return 0


def practice_after_session(settings: Settings) -> None:
    """The trading session is over, so a problem here cannot affect it."""
    try:
        from .backtest import shadow as practice

        if any(map(practice.is_on, practice.TRIALS)):
            print("\nThe session is finished. Next: the ML practice results (Ctrl+C to skip).",
                  flush=True)
            now = SystemClock().now()
            session = StaticNyseCalendar().session(now.astimezone(ET).date())
            ready = session and practice.prices_ready_at(session)
            if ready and session.close <= now < ready:
                print(f"Waiting until {ready.astimezone(ET):%H:%M} ET for today's full prices. "
                      "The bot itself is already closed.", flush=True)
                time.sleep((ready - now).total_seconds())
            print(practice.update_all(settings))
    except KeyboardInterrupt:
        print("Skipped. The next update catches up.")
    except Exception as exc:  # never let practice turn a good session into an error
        print(f"ML practice was not updated ({type(exc).__name__}). "
              "The next update catches up; the session itself is fine.")


def research(settings: Settings, preview: bool) -> int:
    from .agents import research as notes
    from .agents.news import NewsError

    try:
        if preview:
            print(notes.preview(settings))
        else:
            with notes.only_one_run():
                print(notes.run(settings))
    except NewsError as exc:
        print(f"News problem: {exc}", file=sys.stderr)
        return 5
    return 0


def dashboard(settings: Settings, config: Path) -> int:
    """Start the read-only page in its own process, on this computer only."""
    if importlib.util.find_spec("streamlit") is None:
        raise ConfigError('Streamlit is not installed; run: pip install -e ".[dashboard]"')
    app = PROJECT_ROOT / "src" / "trading_bot" / "dashboard" / "app.py"
    command = [
        sys.executable, "-m", "streamlit", "run", str(app), "--server.address", "127.0.0.1",
        "--", str(config.resolve()), settings.storage.backend,
    ]
    env = dashboard_environment(dict(os.environ), set(dotenv_values(PROJECT_ROOT / ".env")))
    # From the project folder, so that .streamlit/config.toml applies.
    process = subprocess.Popen(command, cwd=PROJECT_ROOT, env=env)
    while True:
        try:
            return process.wait()
        except KeyboardInterrupt:
            pass  # Ctrl+C reaches Streamlit too; wait for it to finish


def dashboard_environment(env: dict[str, str], secret_names: set[str]) -> dict[str, str]:
    """The page needs the database only, so it is not given any other key."""
    hidden = {n for n in secret_names if n} | {n for n in env if n.endswith(("_KEY", "_TOKEN"))}
    return {k: v for k, v in env.items() if k not in hidden or k == DB_URL_VARIABLE} | {
        "PYTHONUTF8": "1"
    }


def show_session(settings: Settings) -> int:
    now = SystemClock().now()
    today = now.astimezone(ET).date()
    calendar = StaticNyseCalendar()
    session = calendar.session(today)
    if session is None:
        print(f"{today}: exchange closed.")
        session = adjacent_session(calendar, today, 1)
        print(f"Next session: {session.date}")
    plan = SessionPlan.build(session, settings.risk.no_entry_last_minutes)
    for label, moment in (
        ("Startup", plan.startup), ("Open", session.open), ("Last entry", plan.entry_cutoff),
        ("Close", session.close), ("Shutdown", plan.shutdown),
    ):
        print(f"  {label:<11}{moment.astimezone(ET):%Y-%m-%d %H:%M %Z}")
    if session.date == today:
        print(f"Phase now: {plan.phase_at(now)}")
    print("(Offline calendar: does not know about unscheduled closures.)")
    return 0


def kill_switch(path: Path, action: str) -> int:
    if action == "on":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    elif action == "off":
        path.unlink(missing_ok=True)
    print(f"Kill switch is {'ON: new entries are blocked' if path.exists() else 'off'}.")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trading-bot", description="Paper-only trading research bot. There is no live mode."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument(
        "--storage", choices=("supabase", "sqlite"), help="override storage.backend for this command"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="validate the settings file")
    commands.add_parser("db-check", help="test the Supabase connection and its security")
    commands.add_parser("session", help="show today's or the next exchange session")
    sim = commands.add_parser("simulate", help="run one simulated session instantly")
    sim.add_argument("--scenario", choices=sorted(SCENARIOS), default="demo")
    sim.add_argument("--date", type=date.fromisoformat, default=DEFAULT_SIM_DATE)
    paper = commands.add_parser("paper", help="trade today's session in the Alpaca paper account")
    paper.add_argument("--allow-paper-orders", action="store_true", help="required confirmation")
    test = commands.add_parser("backtest", help="replay past prices; places no orders")
    test.add_argument("action", choices=("download", "run", "rotation", "uptrend", "learn"))
    test.add_argument("--period", choices=("develop", "validate", "final", "earlier"),
                      default="develop")
    test.add_argument("--group", choices=("watchlist", "sectors"), default="watchlist")
    test.add_argument("--final-exam", action="store_true", help="confirm the one-time final test")
    commands.add_parser("scan", help="suggest suitable stocks; changes nothing")
    ml = commands.add_parser("shadow", help="ML model practices on new days; places no orders")
    ml.add_argument("action", choices=("start", "update", "status"))
    commands.add_parser("dashboard", help="open the read-only page in your browser")
    notes = commands.add_parser("research", help="AI notes on watchlist news; cannot trade")
    notes.add_argument("--preview", action="store_true",
                       help="show what would be sent and its highest cost, without calling the AI")
    kill = commands.add_parser("kill-switch", help="block or allow new entries")
    kill.add_argument("action", choices=("on", "off", "status"))
    return parser


def _setup_logging(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)-7s %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(directory / "trading_bot.log", encoding="utf-8"),
        ],
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    load_dotenv(PROJECT_ROOT / ".env")
    try:
        settings = load_settings(args.config)
        if args.storage:
            settings = replace(settings, storage=replace(settings.storage, backend=args.storage))
        if args.command == "check":
            print(f"Settings OK. Mode: {settings.mode}. Storage: {settings.storage.backend}. "
                  f"Watchlist: {', '.join(settings.watchlist)}")
            return 0
        if args.command == "db-check":
            return check_database(settings)
        if args.command == "session":
            return show_session(settings)
        if args.command == "kill-switch":
            return kill_switch(settings.storage.kill_switch_path, args.action)
        if args.command == "dashboard":
            return dashboard(settings, args.config)
        if args.command == "research":
            return research(settings, args.preview)
        if args.command == "scan":
            return scan(settings)
        if args.command == "shadow":
            return shadow(settings, args.action)
        if args.command == "backtest":
            return backtest(settings, args)
        _setup_logging(settings.storage.sqlite_path.parent)
        if args.command == "paper":
            code = run_paper(settings, open_storage, args.allow_paper_orders)
            if code == 0:
                practice_after_session(settings)
            return code
        return simulate(settings, args.scenario, args.date)
    except (ConfigError, CalendarError) as exc:
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 2
    except StorageError as exc:
        print(f"Database problem: {exc}", file=sys.stderr)
        return 3
    except BrokerError as exc:
        print(f"Alpaca problem: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
