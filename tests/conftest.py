from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from trading_bot.broker import MockBroker
from trading_bot.config import load_settings
from trading_bot.engine import TradingEngine
from trading_bot.market_data import InMemoryMarketData, make_bars
from trading_bot.scheduler import SimulatedClock, StaticNyseCalendar, adjacent_session
from trading_bot.storage import SQLiteStorage

FIVE = timedelta(minutes=5)
DAY = date(2026, 6, 16)
# Buy signal on session bar index 4 (09:55); its order fills on the next bar.
DIP = ["100", "97", "94", "94", "96"]


@pytest.fixture
def settings(tmp_path):
    base = load_settings()
    return replace(
        base,
        storage=replace(base.storage, sqlite_path=tmp_path / "t.db",
                        kill_switch_path=tmp_path / "KILL"),
    )


class Harness:
    """Drives an engine bar by bar; `restart` keeps the broker and database."""

    def __init__(self, settings, closes, day=DAY):
        self.settings = settings
        self.calendar = StaticNyseCalendar()
        self.data = InMemoryMarketData({})
        self.clock = SimulatedClock(self.calendar.session(day).open - timedelta(minutes=30))
        self.broker = MockBroker(self.data, self.clock)
        self.runs = 0
        self.open_day(day, closes)

    def open_day(self, day, closes):
        self.session = self.calendar.session(day)
        previous = adjacent_session(self.calendar, day, -1)
        self.bar = 0
        for symbol, path in closes.items():
            path = [Decimal(p) for p in path]
            path += [path[-1]] * (78 - len(path))
            self.data.bars[symbol] = make_bars(
                symbol, previous.close - 25 * FIVE, [path[0]] * 25, FIVE
            ) + make_bars(symbol, self.session.open, path, FIVE)
        self.clock.set(self.session.open - timedelta(minutes=30))
        self.start()

    def start(self):
        self.runs += 1
        self.storage = SQLiteStorage(self.settings.storage.sqlite_path, "test")
        self.engine = TradingEngine(
            self.settings, self.session, self.clock, self.calendar, self.data, self.broker,
            self.storage, "test", f"run-{self.runs}",
        )
        self.engine.startup()

    def restart(self):
        self.storage.close()  # simulates a crash: no shutdown()
        self.start()

    def run(self, bars):
        for _ in range(bars):
            self.bar += 1
            self.clock.set(self.session.open + self.bar * FIVE)
            self.broker.advance(self.clock.now())
            self.engine.step()

    def orders(self, side=None):
        return [o for o in self.storage.orders() if side is None or o.side == side]

    def kinds(self):
        return [e.kind for e in self.storage.events(self.engine.run_id)]


@pytest.fixture
def harness(settings):
    made = []

    def build(closes, cfg=settings, **kwargs):
        made.append(Harness(cfg, closes, **kwargs))
        return made[-1]

    yield build
    for h in made:
        h.storage.close()
