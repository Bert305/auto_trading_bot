"""Real-time session against the Alpaca paper account."""

from __future__ import annotations

import logging
import socket
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

from .alpaca_broker import AlpacaCalendar, AlpacaMarketData, AlpacaPaperBroker, connect
from .broker import BrokerError
from .config import ConfigError, Settings
from .engine import TradingEngine
from .reporting import session_report
from .scheduler import ET, Clock, Phase, SessionPlan, SystemClock, adjacent_session
from .storage import SqlStorage, StorageError

log = logging.getLogger(__name__)

LOCK_PORT = 47653
MAX_CLOCK_DIFFERENCE = timedelta(seconds=5)
MAX_GAP = timedelta(seconds=90)  # longer means the computer probably slept
SETTLE_PASSES = 12


def run_paper(
    settings: Settings, open_storage: Callable[[Settings, str], SqlStorage], allowed: bool
) -> int:
    if settings.mode != "paper":
        raise ConfigError("set 'mode: paper' in config/settings.yaml first")
    if not allowed:
        raise ConfigError("add --allow-paper-orders to confirm that paper orders may be placed")
    settings = replace(settings, watchlist=settings.paper.watchlist)

    with closing(socket.socket()) as lock:
        try:
            # Held until exit and released even after a crash.
            lock.bind(("127.0.0.1", LOCK_PORT))
        except OSError:
            raise ConfigError("another paper session is already running on this computer") from None
        trading, data_client = connect()
        broker, calendar = AlpacaPaperBroker(trading), AlpacaCalendar(trading)
        clock = SystemClock()
        skew = abs(broker.server_time() - clock.now())
        if skew > MAX_CLOCK_DIFFERENCE:
            raise ConfigError(f"this computer's clock is off by {skew}; sync it and try again")

        today = clock.now().astimezone(ET).date()
        session = calendar.session(today)
        if session is None:
            print(f"{today}: the exchange is closed; nothing to do.")
            return 0
        adjacent_session(calendar, today, 1)  # loads next year now if settlement needs it
        plan = SessionPlan.build(session, settings.risk.no_entry_last_minutes)
        if plan.phase_at(clock.now()) in (Phase.REPORTING, Phase.FINISHED):
            print(f"{today}: the session is over; nothing to do.")
            return 0

        strategy = settings.strategy
        interval = timedelta(minutes=strategy.bar_minutes)
        warmup = max(strategy.lookback_bars + 1, strategy.ma_filter_bars)
        data = AlpacaMarketData(data_client, calendar, interval, warmup, settings.watchlist)
        strategy_id = f"{strategy.id}:paper"  # the same ledger every day
        with closing(open_storage(settings, strategy_id)) as storage:
            engine = TradingEngine(
                settings, session, clock, calendar, data, broker, storage, strategy_id,
                uuid.uuid4().hex, max_gap=MAX_GAP,
            )
            return run_loop(engine, clock, time.sleep)


def run_loop(engine: TradingEngine, clock: Clock, sleep: Callable[[float], None]) -> int:
    settings, session = engine.settings.paper, engine.plan.session
    delay = timedelta(seconds=settings.bar_delay_seconds)
    status = "FAILED"
    try:
        engine.startup()
        try:
            bars_done = 0
            while True:
                now = clock.now()
                bars_ready = int((min(now - delay, session.close) - session.open) / engine.interval)
                if bars_ready > bars_done:
                    bars_done = bars_ready
                    engine.step()
                else:
                    engine.tick()
                # Wait for a lost database after the close too, or there is no report.
                over = now >= session.close + delay
                if over and (not engine.storage_down or now >= engine.plan.shutdown):
                    break
                sleep(settings.poll_seconds)
            status = "COMPLETED"
        except KeyboardInterrupt:
            status = "INTERRUPTED"
            print("Stopping: cancelling entries and checking stops (Ctrl+C again to skip)...")
        try:
            _settle(engine, sleep, settings.poll_seconds)
        except KeyboardInterrupt:
            pass
        engine.shutdown(status)
        print(session_report(engine))
    except Exception as exc:
        try:
            engine.record_failure(exc)
        except (StorageError, BrokerError):
            pass  # the next start marks this run as interrupted
        held = ", ".join(f"{p.qty} {s}" for s, p in engine.ledger.positions.items())
        print(f"Session aborted. Last known open positions: {held or 'none'}. Stops already held by "
              "Alpaca stay active until today's close. Check the paper dashboard.", file=sys.stderr)
        raise
    return 0 if status == "COMPLETED" else 130


def _settle(engine: TradingEngine, sleep: Callable[[float], None], seconds: float) -> None:
    """Let a cancelled entry finish and any late fill get its stop."""
    engine.accepting_entries = False
    for _ in range(SETTLE_PASSES):
        engine.tick()
        if not engine.plan.session.open <= engine.clock.now() < engine.plan.session.close:
            return
        if engine.is_settled():
            return
        sleep(seconds)
    log.error("entries or stops are still unsettled; see the report")
