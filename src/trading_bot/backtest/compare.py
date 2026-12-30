"""Random entries with the bot's exits, and buy-and-hold.

`simulate_trade` is a second, separately written version of the exit rules. It
is fast enough for thousands of random entries, and every backtest also uses it
to recompute the engine's own trades. If the two disagree, one has a bug.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from datetime import date, datetime, timedelta

from ..config import Settings
from ..models import Bar
from ..scheduler import Session
from .history import SymbolHistory


def simulate_trade(
    bars: Sequence[Bar], signal: int, session: Session, settings: Settings, slippage_bps: float
) -> tuple[float, float] | None:
    """(entry price, exit price) for a buy signal at the close of bars[signal]."""
    path = trade_path(bars, signal, session, settings, slippage_bps)
    return path and path[:2]


def trade_path(
    bars: Sequence[Bar], signal: int, session: Session, settings: Settings, slippage_bps: float
) -> tuple[float, float, int] | None:
    """(entry price, exit price, index of the exit bar), or None if the entry never fills.

    `bars` are one session's bars.
    """
    strategy, cfg, slip = settings.strategy, settings.risk, slippage_bps / 10_000
    limit = math.floor(
        float(bars[signal].close) * (1 + float(cfg.entry_limit_buffer_pct)) * 100 + 1e-6
    ) / 100
    flatten = session.close - timedelta(minutes=cfg.flatten_minutes_before_close)
    expires = bars[signal].end + timedelta(minutes=cfg.entry_order_ttl_minutes)

    entry = None
    for j in range(signal + 1, len(bars)):
        bar = bars[j]
        if bar.start >= expires:
            return None
        opening = round(float(bar.open) * (1 + slip), 4)
        if opening <= limit:
            entry, protected_from, peak = opening, j, max(opening, float(bar.high))
            break
        if float(bar.low) <= limit:
            entry, protected_from, peak = limit, j + 1, limit
            break
    if entry is None:
        return None

    stop_level = entry * (1 - float(strategy.stop_loss_pct))
    stop = math.ceil(stop_level * 100 - 1e-6) / 100
    for k in range(j, len(bars)):
        bar = bars[k]
        if k >= protected_from and float(bar.low) <= stop:
            return entry, round(min(float(bar.open), stop) * (1 - slip), 4), k
        if k > j:
            peak = max(peak, float(bar.high))
        trail = peak * (1 - float(strategy.trailing_stop_pct))
        if (float(bar.close) <= max(stop_level, trail) or bar.end >= flatten) and k + 1 < len(bars):
            return entry, round(float(bars[k + 1].open) * (1 - slip), 4), k + 1
    return entry, round(float(bars[-1].close) * (1 - slip), 4), len(bars) - 1


def random_pool(
    history: SymbolHistory, sessions: Sequence[Session], settings: Settings, slippage_bps: float,
    size: int, seed: str,
) -> list[float]:
    """Gross returns of buys at random moments when the bot may enter."""
    rng = random.Random(seed)
    cutoff = timedelta(minutes=settings.risk.no_entry_last_minutes)
    returns: list[float] = []
    while len(returns) < size:
        session = rng.choice(sessions)
        bars = history.days.get(session.date, [])
        allowed = [i for i, b in enumerate(bars) if b.end < session.close - cutoff]
        if not allowed:
            continue
        result = simulate_trade(bars, rng.choice(allowed), session, settings, slippage_bps)
        if result:
            returns.append(result[1] / result[0] - 1)
    return returns


def random_averages(
    pools: dict[str, list[float]], symbols: Sequence[str], sets: int, seed: str
) -> list[float]:
    """Average return of many random sets with the same mix of symbols, sorted."""
    rng = random.Random(seed)
    return sorted(sum(rng.choice(pools[s]) for s in symbols) / len(symbols) for _ in range(sets))


def buy_and_hold(
    histories: Sequence[SymbolHistory], sessions: Sequence[Session], start: float
) -> list[tuple[date, float]]:
    """An equal split bought at the first close and never touched, with dividends."""
    first = sessions[0].date
    curve, latest = [], {h.symbol: h.total_return[first] for h in histories}
    for session in sessions:
        for h in histories:
            latest[h.symbol] = h.total_return.get(session.date, latest[h.symbol])
        growth = sum(latest[h.symbol] / h.total_return[first] for h in histories) / len(histories)
        curve.append((session.date, start * growth))
    return curve


def max_drawdown(values: Sequence[float]) -> float:
    """Largest fall from a previous high, as a fraction."""
    peak, worst = -math.inf, 0.0
    for value in values:
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    return worst


def bar_index(bars: Sequence[Bar], end: datetime) -> int:
    return next(i for i, b in enumerate(bars) if b.end == end)
