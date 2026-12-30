"""Download, check and load historical bars. Files live in data/history (gitignored).

Five-minute prices are stored as they traded, not split-adjusted: adjusted old
prices can be around $1, where rounding to whole cents would distort stops. Only
the previous day's warm-up bars are rescaled, on the day a split takes effect.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pandas as pd
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

from ..alpaca_broker import AlpacaCalendar, connect
from ..config import PROJECT_ROOT, ConfigError
from ..models import Bar
from ..scheduler import CalendarError, Session

HISTORY = PROJECT_ROOT / "data" / "history"
INTERVAL = timedelta(minutes=5)
PRICE_COLUMNS = ["open", "high", "low", "close"]


class CachedCalendar:
    """Exchange sessions saved by the downloader."""

    def __init__(self, sessions: Sequence[Session]) -> None:
        self.sessions = list(sessions)
        self._by_date = {s.date: s for s in sessions}
        self._years = {s.date.year for s in sessions}

    @classmethod
    def load(cls, folder: Path) -> CachedCalendar:
        path = folder / "calendar.json"
        if not path.exists():
            raise ConfigError("no price history yet; run 'backtest download' first")
        rows = json.loads(path.read_text(encoding="utf-8"))
        return cls([Session(date.fromisoformat(d), datetime.fromisoformat(o),
                            datetime.fromisoformat(c)) for d, o, c in rows])

    def session(self, day: date) -> Session | None:
        if day.year not in self._years:
            raise CalendarError(f"no saved calendar for {day.year}")
        return self._by_date.get(day)


def download(symbols: Sequence[str], first: date, last: date, folder: Path = HISTORY) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    trading, client = connect()
    calendar = AlpacaCalendar(trading)
    sessions = []
    day = date(2016, 1, 1)
    while day.year <= max(2027, last.year + 1):  # one year extra, for settlement dates
        if found := calendar.session(day):
            sessions.append(found)
        day += timedelta(days=1)
    (folder / "calendar.json").write_text(
        json.dumps([[s.date.isoformat(), s.open.isoformat(), s.close.isoformat()]
                    for s in sessions]), encoding="utf-8")

    jobs = [(s, y) for s in symbols for y in range(first.year, last.year + 1)]
    jobs = [j for j in jobs if not _path(folder, *j).exists()]
    hours = {s.date: s for s in sessions}
    # Early in January a new year has no prices yet.
    started = {s.date.year for s in sessions if s.close < datetime.now(UTC)}
    jobs = [j for j in jobs if j[1] in started]
    print(f"{len(jobs)} symbol-years to download")
    # Three at a time stays under the free limit of 200 requests per minute.
    with ThreadPoolExecutor(3) as pool:
        for name in pool.map(lambda job: _download_year(client, folder, hours, *job), jobs):
            print(f"  saved {name}", flush=True)
        list(pool.map(lambda s: _download_daily(client, folder, s, last), symbols))


def _path(folder: Path, symbol: str, year: int) -> Path:
    return folder / f"{symbol}-{year}.csv.gz"


def _daily_path(folder: Path, symbol: str) -> Path:
    return folder / f"{symbol}-daily.csv.gz"


def _save(frame: pd.DataFrame, path: Path) -> None:
    """Write completely or not at all, so an interrupted download is redone."""
    partial = path.with_suffix(".partial")
    frame.to_csv(partial, index=False, compression="gzip")
    partial.replace(path)


def _download_year(
    client: StockHistoricalDataClient, folder: Path, hours: dict[date, Session],
    symbol: str, year: int,
) -> str:
    sessions = [s for d, s in hours.items() if d.year == year]
    end = min(sessions[-1].close, datetime.now(UTC) - timedelta(minutes=20))
    request = StockBarsRequest(
        symbol_or_symbols=symbol, timeframe=TimeFrame(5, TimeFrameUnit.Minute),
        start=sessions[0].open, end=end, feed=DataFeed.SIP, adjustment=Adjustment.RAW,
    )
    rows = []
    for bar in client.get_stock_bars(request).data.get(symbol, []):
        start = bar.timestamp.astimezone(UTC)
        session = hours.get(start.date())  # regular hours share one date in ET and UTC
        if session and session.open <= start and start + INTERVAL <= session.close:
            rows.append((start.isoformat(), bar.open, bar.high, bar.low, bar.close,
                         int(bar.volume)))
    _save(pd.DataFrame(rows, columns=["start", *PRICE_COLUMNS, "volume"]),
          _path(folder, symbol, year))
    return f"{symbol} {year}: {len(rows)} bars"


def _download_daily(
    client: StockHistoricalDataClient, folder: Path, symbol: str, last: date
) -> None:
    """Closes as traded, split-adjusted, and adjusted for splits and dividends."""
    columns = {}
    for name, kind in (("raw", Adjustment.RAW), ("split", Adjustment.SPLIT),
                       ("total", Adjustment.ALL)):
        request = StockBarsRequest(
            symbol_or_symbols=symbol, timeframe=TimeFrame(1, TimeFrameUnit.Day),
            start=datetime(2016, 1, 1, tzinfo=UTC),
            end=min(datetime(last.year, last.month, last.day, 23, tzinfo=UTC),
                    datetime.now(UTC) - timedelta(minutes=20)),
            feed=DataFeed.SIP, adjustment=kind,
        )
        columns[name] = {b.timestamp.date().isoformat(): b.close
                         for b in client.get_stock_bars(request).data.get(symbol, [])}
    frame = pd.DataFrame(columns).rename_axis("date").reset_index()
    _save(frame, _daily_path(folder, symbol))


@dataclass
class SymbolHistory:
    symbol: str
    days: dict[date, list[Bar]]  # prices as traded
    split_factor: dict[date, Fraction]  # new shares per old share on that date
    total_return: dict[date, float]  # closes including dividends

    def with_warmup(self, previous: date, today: date) -> list[Bar]:
        before = self.days.get(previous, [])
        if (factor := self.split_factor.get(today, Fraction(1))) != 1:
            before = [_rescale(b, factor) for b in before]
        return before + self.days.get(today, [])


def _rescale(bar: Bar, factor: Fraction) -> Bar:
    def scaled(price: Decimal) -> Decimal:
        return (price * factor.denominator / factor.numerator).quantize(Decimal("0.0001"))

    return Bar(bar.symbol, bar.start, bar.interval, scaled(bar.open), scaled(bar.high),
               scaled(bar.low), scaled(bar.close), bar.volume)


def split_factors(raw: Sequence[float], adjusted: Sequence[float]) -> list[Fraction]:
    """Splits show up as a jump in the ratio between raw and adjusted closes."""
    ratios = [r / a for r, a in zip(raw, adjusted)]
    factors = [Fraction(1)]
    for before, after in zip(ratios, ratios[1:]):
        jump = before / after
        factors.append(
            Fraction(1) if abs(jump - 1) < 0.02 else Fraction(jump).limit_denominator(20)
        )
    return factors


def load(symbol: str, first: date, last: date, folder: Path = HISTORY) -> SymbolHistory:
    days: dict[date, list[Bar]] = {}
    for year in range(first.year, last.year + 1):
        path = _path(folder, symbol, year)
        if not path.exists():
            raise ConfigError(f"no history for {symbol} {year}; run 'backtest download' first")
        for start, o, h, low, c, volume in pd.read_csv(path, dtype=str).itertuples(index=False):
            begins = datetime.fromisoformat(start)
            if first <= begins.date() <= last:
                days.setdefault(begins.date(), []).append(
                    Bar(symbol, begins, INTERVAL, Decimal(o), Decimal(h), Decimal(low),
                        Decimal(c), int(volume)))
    daily = pd.read_csv(_daily_path(folder, symbol))
    dates = [date.fromisoformat(d) for d in daily["date"]]
    return SymbolHistory(
        symbol, days, dict(zip(dates, split_factors(daily["raw"], daily["split"]))),
        dict(zip(dates, daily["total"])),
    )


def completeness(history: SymbolHistory, sessions: Sequence[Session]) -> tuple[int, int]:
    """(bars present, bars expected) in regular hours."""
    expected = sum(int((s.close - s.open) / INTERVAL) for s in sessions)
    return sum(len(history.days.get(s.date, [])) for s in sessions), expected
