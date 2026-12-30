"""Run the real TradingEngine over historical days.

Order of events for the bar that starts at time T:
  1. step at T: the engine sees only bars completed by T and may place orders;
  2. market and limit orders fill at this bar's opening price, plus slippage;
  3. tick a few seconds later: the engine places the stop, as it would live;
  4. the rest of the bar trades: a stop fills if the low reaches it.
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from ..broker import PRICE_STEP, MockBroker
from ..config import PROJECT_ROOT, Settings, StrategyConfig
from ..engine import TradingEngine
from ..models import Bar, Fill, OrderStatus, OrderType, Purpose, Side
from ..scheduler import Session, SimulatedClock
from ..storage import SQLiteStorage
from .history import CachedCalendar, SymbolHistory

STRATEGY_ID = "backtest"


class ReplayData:
    def __init__(self) -> None:
        self._bars: dict[str, list[Bar]] = {}
        self._ends: dict[str, list[datetime]] = {}
        self._by_start: dict[tuple[str, datetime], Bar] = {}

    def load_day(self, bars: dict[str, list[Bar]]) -> None:
        self._bars = bars
        self._ends = {s: [b.end for b in rows] for s, rows in bars.items()}
        self._by_start = {(s, b.start): b for s, rows in bars.items() for b in rows}

    def get_bars(self, symbol: str, now: datetime) -> list[Bar]:
        return self._bars[symbol][: bisect_right(self._ends[symbol], now)]

    def starting_at(self, symbol: str, start: datetime) -> Bar | None:
        """Only the replay broker may use this: the bar is not finished yet."""
        return self._by_start.get((symbol, start))


class ReplayBroker(MockBroker):
    def open_bar(self, start: datetime) -> None:
        for client_id, request, bar in self._working(start):
            if request.order_type is OrderType.STOP:
                continue
            price = self._slip(bar.open, request.side)
            if request.limit_price is None or price <= request.limit_price:
                self._fill(client_id, price, bar.start)

    def trade_bar(self, start: datetime) -> None:
        for client_id, request, bar in self._working(start):
            during = bar.start + bar.interval / 2
            if request.order_type is OrderType.STOP and bar.low <= request.stop_price:
                worst = min(bar.open, request.stop_price)
                self._fill(client_id, self._slip(worst, Side.SELL), during)
            elif request.order_type is OrderType.LIMIT and bar.low <= request.limit_price:
                self._fill(client_id, request.limit_price, during)

    def _working(self, start: datetime):
        for client_id, order in list(self._orders.items()):
            if order.status.is_terminal:
                continue
            if bar := self._data.starting_at(order.symbol, start):
                yield client_id, self._requests[client_id], bar

    def _slip(self, price: Decimal, side: Side) -> Decimal:
        sign = 1 if side is Side.BUY else -1
        return (price * (1 + sign * self._slippage)).quantize(PRICE_STEP)

    def _fill(self, client_id: str, price: Decimal, at: datetime) -> None:
        order = self._orders.pop(client_id)  # moved to the end, as finished
        self._orders[client_id] = replace(
            order, filled_qty=order.qty, status=OrderStatus.FILLED
        )
        self._fills.append(Fill(f"fill-{len(self._fills)}", client_id, order.symbol, order.side,
                                order.qty, price, at))
        change = order.qty if order.side is Side.BUY else -order.qty
        held = self.positions.pop(order.symbol, Decimal(0)) + change
        if held:
            self.positions[order.symbol] = held


@dataclass(frozen=True)
class Trade:
    symbol: str
    signal_at: datetime
    entered: datetime
    exited: datetime
    qty: Decimal
    entry_price: Decimal
    exit_price: Decimal
    exit_reason: str

    @property
    def pnl(self) -> Decimal:
        return self.qty * (self.exit_price - self.entry_price)

    @property
    def gross_return(self) -> float:
        return float(self.exit_price / self.entry_price - 1)


@dataclass
class Replay:
    trades: list[Trade]
    equity: list[tuple[date, Decimal]]  # after every session, before fees
    days_replayed: int
    events: dict[str, int]
    still_held: dict[str, Decimal]


def may_signal(bars: Sequence[Bar], params: StrategyConfig) -> bool:
    """Could any dip episode begin here? A quick test that never misses one."""
    highs, closes = [float(b.high) for b in bars], [float(b.close) for b in bars]
    limit = 1 - float(params.dip_pct) + 1e-6
    n = params.lookback_bars
    return any(closes[i] <= max(highs[i - n : i]) * limit for i in range(n, len(bars)))


def replay(
    settings: Settings,
    histories: dict[str, SymbolHistory],
    calendar: CachedCalendar,
    sessions: Sequence[Session],
    slippage_bps: Decimal,
    skip_quiet_days: bool = True,
    entry_days: dict[str, set[date]] | None = None,
) -> Replay:
    """Trade every session after the first, carrying one ledger forward.

    Days on which no dip can begin are skipped when nothing is held: the engine
    would do nothing on them. A test checks that skipping changes no result.
    With `entry_days`, the engine is only shown symbols that may be bought that day.
    """
    symbols = tuple(histories)
    settings = replace(
        settings, mode="dry_run", watchlist=symbols,
        storage=replace(settings.storage, store_market_bars=False,
                        kill_switch_path=PROJECT_ROOT / "data" / "no-kill-switch-in-backtests"),
    )
    clock, data = SimulatedClock(sessions[0].open), ReplayData()
    broker = ReplayBroker(data, clock, slippage_bps)
    storage = SQLiteStorage(":memory:", STRATEGY_ID)
    equity, days, events = [], 0, {}
    current = settings.risk.initial_allocation
    engine_log = logging.getLogger("trading_bot.engine")
    level = engine_log.level
    engine_log.setLevel(logging.CRITICAL + 1)
    try:
        for previous, session in zip(sessions, sessions[1:]):
            shown = tuple(s for s in symbols if entry_days is None or s in broker.positions
                          or session.date in entry_days[s])
            bars = {s: histories[s].with_warmup(previous.date, session.date) for s in shown}
            active = [s for s in shown if may_signal(bars[s], settings.strategy)]
            if active or broker.positions or (shown and not skip_quiet_days):
                data.load_day(bars)
                clock.set(session.open - timedelta(minutes=30))
                engine = TradingEngine(replace(settings, watchlist=shown), session, clock, calendar,
                                       data, broker, storage, STRATEGY_ID,
                                       session.date.isoformat())
                _run_day(engine, session, clock, broker)
                current = engine.daily.ending_equity
                days += 1
                for event in storage.events(session.date.isoformat()):
                    events[event.kind] = events.get(event.kind, 0) + 1
            equity.append((session.date, current))
        trades = _trades(storage)
        for t in trades:
            if entry_days is not None and t.entered.date() not in entry_days[t.symbol]:
                raise RuntimeError(f"bought on a day that was not allowed: {t}")
        return Replay(trades, equity, days, events, dict(broker.positions))
    finally:
        engine_log.setLevel(level)
        storage.close()


def _run_day(
    engine: TradingEngine, session: Session, clock: SimulatedClock, broker: ReplayBroker
) -> None:
    engine.startup()
    now = session.open
    while now < session.close:
        broker.open_bar(now)
        clock.set(now + timedelta(seconds=5))
        engine.tick()
        broker.trade_bar(now)
        now += engine.interval
        clock.set(now)
        if now >= session.close:
            broker.expire_day_orders()
        engine.step()
    engine.shutdown("COMPLETED")


def _trades(storage: SQLiteStorage) -> list[Trade]:
    orders = {o.client_order_id: o for o in storage.orders()}
    entries: dict[str, Fill] = {}
    trades = []
    for fill in storage.fills():
        order = orders[fill.client_order_id]
        if order.purpose is Purpose.ENTRY:
            entries[fill.symbol] = fill
            continue
        entry = entries.pop(fill.symbol)
        reason = (
            "stop" if order.purpose is Purpose.STOP
            else "end of day" if order.reason.startswith("end of day")
            else "trailing"
        )
        trades.append(Trade(fill.symbol, orders[entry.client_order_id].created_at, entry.filled_at,
                            fill.filled_at, fill.qty, entry.price, fill.price, reason))
    return trades


def sessions_between(
    calendar: CachedCalendar, first: date, last: date
) -> list[Session]:
    return [s for s in calendar.sessions if first <= s.date <= last]
