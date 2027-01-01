"""Stock filter (Stage 2A): which stocks are suitable for the bot to watch?

It answers "can this be traded cheaply and reliably?", not "will it go up?". It
places no orders and never changes the bot's list: it saves a suggestion, and the
owner decides. The rules were fixed on 2027-01-01, before the first list was made.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from statistics import fmean, median
from typing import Any

from .config import PROJECT_ROOT, ConfigError, Settings
from .scheduler import ET, Session, StaticNyseCalendar, SystemClock, adjacent_session

FOLDER = PROJECT_ROOT / "data" / "scanner"
TARGET = 40  # stocks in the finished list, including those the bot already watches
MIN_PRICE = 10.0
MIN_DOLLARS = 500e6  # typical value traded per day
MIN_ATR = 0.02  # average true range, as a share of the price
MAX_SPREAD_BPS = 5.0  # crossing it costs half per side, so the assumed 5 bps per side covers it
MIN_LIVE_BARS = 0.95  # share of 5-minute bars present on the free live feed
DAYS = 20
YEAR = 245  # trading days; a full year has about 251
LIVE_DAYS = 5
TOGETHER = 0.6  # correlation of half-hour moves that counts as "moves together"
MAX_TOGETHER = 5  # a stock is refused if it moves together with more than this many on the list
ASSUMED_BPS = 5.0  # the backtest's normal slippage per side

# The project allows no leverage. Names are all there is to go by, so this is broad.
_LEVERAGED = re.compile(
    r"\b[1-5](\.\d+)?x\b|\bultra|leverag|inverse|\bbear\b|\bbull\b|\bshort\b|\bvix\b|volatility",
    re.IGNORECASE)


@dataclass
class Stock:
    symbol: str
    name: str
    price: float = 0.0
    dollars: float = 0.0
    atr: float = 0.0
    live: float = 0.0
    spread_bps: float | None = None
    together_with: int = 0
    status: str = ""  # watching, added or rejected
    reason: str = ""


@dataclass
class Scan:
    created_at: str
    last_session: str
    funnel: list[tuple[str, int]] = field(default_factory=list)
    stocks: list[Stock] = field(default_factory=list)
    rejected: list[Stock] = field(default_factory=list)


def is_leveraged(name: str) -> bool:
    return bool(_LEVERAGED.search(name))


def average_true_range(days: Sequence[tuple[float, float, float]]) -> float:
    """Of (high, low, close) days: the average true range as a share of the last close."""
    ranges = [max(h, before[2]) - min(low, before[2])
              for before, (h, low, _) in zip(days, days[1:])]
    return fmean(ranges) / days[-1][2] if ranges else 0.0


def correlation(a: dict[datetime, float], b: dict[datetime, float]) -> float:
    shared = sorted(a.keys() & b.keys())
    if len(shared) < 50:
        return 1.0  # too little to tell, so assume the worst
    x, y = [a[t] for t in shared], [b[t] for t in shared]
    mx, my = fmean(x), fmean(y)
    sxx, syy = sum((v - mx) ** 2 for v in x), sum((v - my) ** 2 for v in y)
    if not sxx or not syy:
        return 1.0
    return sum((u - mx) * (v - my) for u, v in zip(x, y)) / (sxx * syy) ** 0.5


def choose(
    watching: Sequence[Stock], candidates: Iterable[Stock],
    moves: dict[str, dict[datetime, float]], spread: Callable[[str], float | None],
    target: int = TARGET,
) -> tuple[list[Stock], list[Stock]]:
    """(list, rejected). Busiest first; spreads are only looked up when still needed."""
    chosen, rejected = list(watching), []
    for stock in watching:
        stock.status, stock.spread_bps = "watching", spread(stock.symbol)
    together = {s.symbol: {o.symbol for o in chosen if o is not s and correlation(
        moves.get(s.symbol, {}), moves.get(o.symbol, {})) >= TOGETHER} for s in chosen}
    for stock in sorted(candidates, key=lambda s: -s.dollars):
        if len(chosen) >= target:
            break
        near = {s.symbol for s in chosen if correlation(
            moves.get(stock.symbol, {}), moves.get(s.symbol, {})) >= TOGETHER}
        if len(near) > MAX_TOGETHER:
            stock.status, stock.reason = "rejected", f"moves together with {len(near)} on the list"
        elif (found := spread(stock.symbol)) is None or found > MAX_SPREAD_BPS:
            stock.spread_bps, stock.status = found, "rejected"
            stock.reason = "no spread data" if found is None else f"spread {found:.1f} bps"
        else:
            stock.spread_bps, stock.status = found, "added"
            chosen.append(stock)
            together[stock.symbol] = near
            for symbol in near:
                together[symbol].add(stock.symbol)
            continue
        rejected.append(stock)
    for stock in chosen:
        stock.together_with = len(together[stock.symbol])
    return chosen, rejected


class AlpacaSource:
    """Delayed full-market prices, all within the free plan."""

    PER_MINUTE = 150  # the free plan allows 200

    def __init__(self, now: datetime) -> None:
        from .alpaca_broker import connect

        self._trading, self._data = connect()
        self._end = now - timedelta(minutes=20)
        self._next = 0.0

    def _wait(self) -> None:
        time.sleep(max(0.0, self._next - time.monotonic()))
        self._next = time.monotonic() + 60 / self.PER_MINUTE

    def assets(self) -> dict[str, str]:
        from alpaca.trading.enums import AssetClass, AssetStatus
        from alpaca.trading.requests import GetAssetsRequest

        rows = self._trading.get_all_assets(GetAssetsRequest(
            status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY))
        return {r["symbol"]: r["name"] or "" for r in rows if r["tradable"] and r["fractionable"]
                and r["exchange"] != "OTC" and r["symbol"].isalpha()}

    def bars(self, symbols: Sequence[str], minutes: int, start: datetime,
             live: bool = False) -> dict[str, list[Any]]:
        """`minutes` of 0 means whole days. Split-adjusted."""
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

        frame = TimeFrame(minutes, TimeFrameUnit.Minute) if minutes else TimeFrame.Day
        found: dict[str, list[Any]] = {}
        for i in range(0, len(symbols), 500):
            self._wait()
            found |= self._data.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=list(symbols[i:i + 500]), timeframe=frame, start=start,
                end=self._end, adjustment=Adjustment.SPLIT,
                feed=DataFeed.IEX if live else DataFeed.SIP)).data
        return found

    def spread(self, symbol: str, session: Session) -> float | None:
        """Typical spread in basis points: the median of three moments in the session."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockQuotesRequest

        middles = []
        for share in (0.125, 0.5, 0.875):
            self._wait()
            start = session.open + share * (session.close - session.open)
            quotes = self._data.get_stock_quotes(StockQuotesRequest(
                symbol_or_symbols=symbol, start=start, end=start + timedelta(minutes=5),
                limit=200, feed=DataFeed.SIP)).data.get(symbol, [])
            good = [(q.ask_price - q.bid_price) / (q.ask_price + q.bid_price) * 20_000
                    for q in quotes if q.ask_price > q.bid_price > 0]
            if good:
                middles.append(median(good))
        return median(middles) if middles else None


def scan(settings: Settings, source: Any, sessions: Sequence[Session], now: datetime) -> Scan:
    """`sessions` are the last finished ones, oldest first."""
    watching = settings.paper.watchlist
    result = Scan(now.isoformat(), sessions[-1].date.isoformat())
    names = source.assets()
    result.funnel.append(("Tradable, listed, fractional shares", len(names)))
    for symbol in watching:
        names.setdefault(symbol, "no longer offered with fractional shares")

    daily = source.bars(sorted(names), 0, sessions[-DAYS - 1].open - timedelta(hours=12))
    stocks = {}
    for symbol, rows in daily.items():
        if len(rows) < DAYS:
            continue
        stocks[symbol] = Stock(
            symbol, names[symbol], rows[-1].close, median(r.volume * r.vwap for r in rows),
            average_true_range([(r.high, r.low, r.close) for r in rows]))

    left = [s for s in stocks.values() if s.symbol not in watching]

    def keep(label: str, test: Callable[[Stock], bool], reason: str = "") -> None:
        nonlocal left
        for stock in left if reason else ():
            if not test(stock):
                stock.status, stock.reason = "rejected", reason
                result.rejected.append(stock)
        left = [s for s in left if test(s)]
        result.funnel.append((label, len(left)))

    keep(f"Price of ${MIN_PRICE:.0f} or more, not watched yet", lambda s: s.price >= MIN_PRICE)
    keep(f"${MIN_DOLLARS / 1e6:.0f}M or more traded a day", lambda s: s.dollars >= MIN_DOLLARS)
    keep(f"Moves {MIN_ATR:.0%} or more a day", lambda s: s.atr >= MIN_ATR)
    keep("Not leveraged, inverse or volatility funds", lambda s: not is_leveraged(s.name),
         "leveraged, inverse or volatility fund")
    year_ago = sessions[-1].open - timedelta(days=372)
    # Ask up to today: for past dates alone, Alpaca answers with whichever company used
    # the ticker back then. SPCX was an old fund before it was SpaceX.
    year = source.bars([s.symbol for s in left], 0, year_ago)
    keep("At least a year of prices", lambda s: len(year.get(s.symbol, [])) >= YEAR,
         "less than a year old")

    known = [stocks[s] for s in watching if s in stocks]
    both = [s.symbol for s in (*known, *left)]
    used = sessions[-LIVE_DAYS:]
    live = source.bars(both, 5, used[0].open, live=True)
    expected = sum(int((s.close - s.open) / timedelta(minutes=5)) for s in used)
    for stock in (*known, *left):
        present = sum(any(s.open <= r.timestamp < s.close for s in used)
                      for r in live.get(stock.symbol, []))
        stock.live = present / expected
    keep(f"Live prices at least {MIN_LIVE_BARS:.0%} complete", lambda s: s.live >= MIN_LIVE_BARS,
         "gaps in the live prices")

    half_hours = source.bars(both, 30, sessions[-DAYS].open)
    moves = {symbol: {r.timestamp: r.close / r.open - 1 for r in rows
                      if any(s.open <= r.timestamp < s.close for s in sessions[-DAYS:])}
             for symbol, rows in half_hours.items()}
    result.stocks, refused = choose(
        known, left, moves, lambda symbol: source.spread(symbol, sessions[-1]))
    result.rejected += refused
    added = sum(s.status == "added" for s in result.stocks)
    result.funnel.append(("Cheap spread and not too similar to the others", added))
    return result


def run(settings: Settings, folder: Path = FOLDER) -> str:
    now, calendar = SystemClock().now(), StaticNyseCalendar()
    today = calendar.session(now.astimezone(ET).date())
    if today and today.open - timedelta(minutes=30) <= now < today.close + timedelta(minutes=20):
        raise ConfigError("run the scan outside market hours, so the bot keeps its data allowance")
    sessions: list[Session] = []
    day = now.astimezone(ET).date() + timedelta(days=1)
    while len(sessions) < DAYS + 1:
        session = adjacent_session(calendar, day, -1)
        day = session.date
        if session.close + timedelta(minutes=20) <= now:
            sessions.insert(0, session)
    result = scan(settings, AlpacaSource(now), sessions, now)
    folder.mkdir(parents=True, exist_ok=True)
    partial = folder / "scan.partial"
    partial.write_text(json.dumps(asdict(result), indent=1), encoding="utf-8")
    partial.replace(folder / f"{now.astimezone(ET):%Y-%m-%d}.json")
    return summary(result)


def summary(result: Scan) -> str:
    lines = ["=== Stock filter: suitable to trade, not a prediction ===",
             f"Prices up to {result.last_session}", ""]
    lines += [f"{count:>6}  {label}" for label, count in result.funnel]
    lines += ["", f"{'':7}{'price':>9} {'$/day':>8} {'moves':>6} {'spread':>8} {'live':>5} similar"]
    for s in result.stocks:
        spread = "?" if s.spread_bps is None else f"{s.spread_bps:.1f} bps"
        lines.append(f"{s.symbol:<7}{s.price:>9.2f} {s.dollars / 1e9:>6.1f}bn {s.atr:>6.1%} "
                     f"{spread:>8} {s.live:>5.0%} {s.together_with:>7}  {s.status:<8} {s.name[:40]}")
    spreads = [s.spread_bps for s in result.stocks if s.spread_bps is not None]
    if spreads:
        lines += ["", f"Crossing the spread costs about {median(spreads) / 2:.1f} bps per side here "
                      f"(worst {max(spreads) / 2:.1f}). The backtests assume {ASSUMED_BPS:.0f}."]
    lines += [f"Refused at the last steps: {len(result.rejected)} (see the dashboard).", "",
              "The bot's list has not changed. To use this one, put it under paper: watchlist:",
              f"  watchlist: [{', '.join(s.symbol for s in result.stocks)}]"]
    return "\n".join(lines)
