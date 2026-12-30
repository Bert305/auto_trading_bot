"""Which days each symbol may be bought on, for the "dips in an uptrend" test."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from pathlib import Path

import pandas as pd

from ..scheduler import Session
from .history import HISTORY, _daily_path


def uptrend_days(closes: Sequence[tuple[date, float]], average: int) -> set[date]:
    """Days whose PREVIOUS close was above the average of the `average` closes up to it.

    Only finished days are used, so the answer is known before the market opens.
    """
    days = set()
    for i in range(average, len(closes)):
        window = [c for _, c in closes[i - average : i]]
        if window[-1] > sum(window) / average:
            days.add(closes[i][0])
    return days


def load_closes(
    symbol: str, sessions: Sequence[Session], folder: Path = HISTORY
) -> list[tuple[date, float]]:
    """Split-adjusted closes. Refuses gaps, which would shift the average."""
    daily = pd.read_csv(_daily_path(folder, symbol))
    closes = dict(zip((date.fromisoformat(d) for d in daily["date"]), daily["split"]))
    missing = [s.date for s in sessions if not closes.get(s.date, 0) > 0]
    if missing:
        raise RuntimeError(f"{symbol} has no daily close on {missing[0]}")
    return [(s.date, float(closes[s.date])) for s in sessions]
