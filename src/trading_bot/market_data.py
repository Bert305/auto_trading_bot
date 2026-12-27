"""Market data interface, validation, and a deterministic mock source."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from .models import Bar
from .scheduler import ET, Session

CENT = Decimal("0.01")
GAP = Decimal("0.05")  # scripted moves above 5% in one bar open at the new price


class MarketData(Protocol):
    def get_bars(self, symbol: str, now: datetime) -> list[Bar]:
        """Bars completed at or before `now`, oldest first, including warm-up."""
        ...


@dataclass(frozen=True)
class DataCheck:
    """`exit_problem` means the latest price is unusable for anything.

    `entry_problem` also covers defects (such as gaps) that spoil the indicator
    history but leave the latest price good enough to manage an open position.
    """

    exit_problem: str | None = None
    entry_problem: str | None = None


def check_bars(
    bars: Sequence[Bar], now: datetime, interval: timedelta, max_age: timedelta, lookback: int
) -> DataCheck:
    def bad(reason: str) -> DataCheck:
        return DataCheck(reason, reason)

    if not bars:
        return bad("no market data")
    last = bars[-1]
    if last.end > now:
        return bad("latest bar is incomplete or in the future")
    if now - last.end > max_age:
        return bad(f"stale data: latest bar ended {int((now - last.end).total_seconds())}s ago")
    if problem := _price_problem(last):
        return bad(problem)
    for older, newer in zip(bars, bars[1:]):
        if newer.start <= older.start:
            return bad("bars are duplicated or out of order")
    for bar in bars:
        if bar.symbol != last.symbol or bar.interval != interval:
            return bad("bars mix symbols or intervals")
        if problem := _price_problem(bar):
            return DataCheck(entry_problem=problem)
    recent = bars[-(lookback + 1) :]
    for older, newer in zip(recent, recent[1:]):
        same_day = older.start.astimezone(ET).date() == newer.start.astimezone(ET).date()
        if same_day and newer.start != older.end:
            return DataCheck(entry_problem=f"missing bars after {older.end.isoformat()}")
    return DataCheck()


def _price_problem(bar: Bar) -> str | None:
    prices = (bar.open, bar.high, bar.low, bar.close)
    if not all(p.is_finite() and p > 0 for p in prices) or bar.volume < 0:
        return "invalid price or volume"
    if bar.high != max(prices) or bar.low != min(prices):
        return "inconsistent open/high/low/close"
    return None


class InMemoryMarketData:
    """Serves fixed bars but only reveals those completed by `now`."""

    def __init__(self, bars: dict[str, list[Bar]]) -> None:
        self.bars = bars

    def get_bars(self, symbol: str, now: datetime) -> list[Bar]:
        return [b for b in self.bars.get(symbol, []) if b.end <= now]


# --- Deterministic scenarios ------------------------------------------------
# Each path is (bar number, closing price); prices in between are interpolated
# and the last price holds until the close. There is no randomness.
Path = list[tuple[int, str]]

SCENARIOS: dict[str, list[Path]] = {
    # 1: dip, recovery, rally, trailing-stop exit.
    # 2: dip, recovery, then a crash that trips the daily loss threshold.
    # 3: a valid dip and recovery after the lock, so the entry must be refused.
    "demo": [
        [(0, "100"), (5, "94"), (8, "97"), (16, "104"), (20, "100.2")],
        [(0, "50"), (4, "50"), (9, "47"), (12, "48.5"), (14, "48.5"), (15, "39")],
        [(0, "80"), (16, "80"), (22, "75"), (26, "78")],
    ],
    # Nothing moves enough to trade.
    "flat": [[(0, "100")]],
    # Buys and never reaches a stop, so the end-of-day rule has to sell.
    "end-of-day": [[(0, "100"), (5, "94"), (8, "97"), (16, "98")], [(0, "50")]],
}


def build_scenario(
    name: str,
    symbols: Sequence[str],
    previous: Session,
    session: Session,
    interval: timedelta,
    warmup_bars: int,
) -> InMemoryMarketData:
    paths = SCENARIOS[name]
    data = {}
    for n, symbol in enumerate(symbols):
        path = paths[min(n, len(paths) - 1)]
        first = Decimal(path[0][1])
        warm_start = previous.close - warmup_bars * interval
        bars = make_bars(symbol, warm_start, [first] * warmup_bars, interval)
        count = int((session.close - session.open) / interval)
        bars += make_bars(symbol, session.open, [_price_at(path, i) for i in range(count)], interval)
        data[symbol] = bars
    return InMemoryMarketData(data)


def make_bars(
    symbol: str, start: datetime, closes: Sequence[Decimal], interval: timedelta
) -> list[Bar]:
    """Build consistent bars from closes. Each opens at the prior close, or after a gap."""
    bars = []
    previous = closes[0] if closes else Decimal(0)
    for i, raw in enumerate(closes):
        close = raw.quantize(CENT)
        gapped = abs(close - previous) > previous * GAP
        open_ = close if gapped else previous.quantize(CENT)
        bars.append(
            Bar(symbol, start + i * interval, interval, open_, max(open_, close),
                min(open_, close), close, 10_000)
        )
        previous = close
    return bars


def _price_at(path: Path, i: int) -> Decimal:
    for (x0, p0), (x1, p1) in zip(path, path[1:]):
        if x0 <= i <= x1:
            return Decimal(p0) + (Decimal(p1) - Decimal(p0)) * (i - x0) / (x1 - x0)
    return Decimal(path[-1][1])
