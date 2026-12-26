"""Command line entry point: `python -m trading_bot --help`."""

from __future__ import annotations

import argparse
import logging
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

from .broker import MockBroker
from .config import DEFAULT_CONFIG, PROJECT_ROOT, ConfigError, Settings, load_settings
from .engine import TradingEngine
from .market_data import SCENARIOS, build_scenario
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
from .storage import SQLiteStorage

DEFAULT_SIM_DATE = date(2026, 6, 16)


def simulate(settings: Settings, scenario: str, day: date) -> int:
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
    storage = SQLiteStorage(settings.storage.sqlite_path, strategy_id)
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
    finally:
        storage.close()
    return 0 if status == "COMPLETED" else 130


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
        prog="trading-bot", description="Paper-only trading research bot (Phase 1: offline)."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="validate the settings file")
    commands.add_parser("session", help="show today's or the next exchange session")
    sim = commands.add_parser("simulate", help="run one simulated session instantly")
    sim.add_argument("--scenario", choices=sorted(SCENARIOS), default="demo")
    sim.add_argument("--date", type=date.fromisoformat, default=DEFAULT_SIM_DATE)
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
        if args.command == "check":
            print(f"Settings OK. Mode: {settings.mode}. Watchlist: {', '.join(settings.watchlist)}")
            return 0
        if args.command == "session":
            return show_session(settings)
        if args.command == "kill-switch":
            return kill_switch(settings.storage.kill_switch_path, args.action)
        _setup_logging(settings.storage.sqlite_path.parent)
        return simulate(settings, args.scenario, args.date)
    except (ConfigError, CalendarError) as exc:
        print(f"Cannot start: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
