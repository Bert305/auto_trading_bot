"""Daily prices from before 2016, from Tiingo's free plan (personal use only).

Only the token, ticker symbols and dates are sent. Files stay in
data/history/tiingo, which is gitignored because the data may not be shared.
"""

from __future__ import annotations

import http.client
import json
import os
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import pandas as pd

from ..config import ConfigError
from . import plan
from .history import HISTORY, _save
from .rotation import DailyPrices, choose, load_daily

HOST = "api.tiingo.com"
FOLDER = HISTORY / "tiingo"
FIELDS = ["open", "high", "low", "close", "adjOpen", "adjClose", "divCash", "splitFactor"]


def download(symbols: Sequence[str], folder: Path = FOLDER) -> None:
    """Up to the end of 2021 only: later years are still unseen on purpose."""
    token = os.environ.get("TIINGO_API_TOKEN", "").strip()
    if not token:
        raise ConfigError("TIINGO_API_TOKEN is missing from .env")
    folder.mkdir(parents=True, exist_ok=True)
    first, last = plan.EARLIER[0], plan.PERIODS["develop"][1]
    for symbol in symbols:
        if (folder / f"{symbol}.csv.gz").exists():
            continue
        connection = http.client.HTTPSConnection(HOST, timeout=60)
        try:
            # The token goes in a header, so it cannot show up in a URL or an error.
            connection.request(
                "GET", f"/tiingo/daily/{symbol}/prices?startDate={first}&endDate={last}",
                headers={"Authorization": f"Token {token}", "Accept": "application/json"})
            response = connection.getresponse()
            body = response.read()
        except (OSError, http.client.HTTPException) as error:
            raise ConfigError(f"could not reach Tiingo: {type(error).__name__}") from None
        finally:
            connection.close()
        if response.status != 200:
            raise ConfigError(f"Tiingo answered HTTP {response.status} for {symbol}")
        rows = json.loads(body)
        if not isinstance(rows, list) or not rows:
            raise ConfigError(f"Tiingo returned no prices for {symbol}")
        frame = pd.DataFrame(rows)
        frame["date"] = frame["date"].str[:10]
        _save(frame[["date", *FIELDS]], folder / f"{symbol}.csv.gz")
        print(f"  saved {symbol}: {len(frame)} days from {frame['date'].iloc[0]}", flush=True)


def _frame(symbol: str, folder: Path) -> pd.DataFrame:
    path = folder / f"{symbol}.csv.gz"
    if not path.exists():
        raise ConfigError("no Tiingo prices yet; run 'backtest download --period earlier' first")
    return pd.read_csv(path).set_index("date")


def load(symbols: Sequence[str], last: date, folder: Path = FOLDER) -> DailyPrices:
    frames = {s: _frame(s, folder) for s in symbols}
    opens = pd.DataFrame({s: f["adjOpen"] for s, f in frames.items()})
    closes = pd.DataFrame({s: f["adjClose"] for s, f in frames.items()})
    opens, closes = (t[t.index <= last.isoformat()] for t in (opens, closes))
    if any(t.isna().any().any() or (t <= 0).any().any() for t in (opens, closes)):
        raise ConfigError("Tiingo prices have gaps")
    return DailyPrices([date.fromisoformat(d) for d in closes.index],
                       {s: opens[s].tolist() for s in symbols},
                       {s: closes[s].tolist() for s in symbols})


def check(symbols: Sequence[str], folder: Path = FOLDER, alpaca: Path = HISTORY) -> str:
    """Compare with Alpaca where both have data, and look for oddities before that."""
    first, last = plan.PERIODS["develop"]
    ours, theirs = load(symbols, last, folder), load_daily(symbols, last, alpaca)
    start = ours.dates.index(theirs.dates[0])
    same_days = ours.dates[start:] == theirs.dates
    lines = [f"Same trading days as Alpaca, 2016-2021: {'yes' if same_days else 'NO'}"]
    ok = same_days
    if same_days:
        for s in symbols:
            a = pd.DataFrame({"o": ours.open[s][start:], "c": ours.close[s][start:]})
            b = pd.DataFrame({"o": theirs.open[s], "c": theirs.close[s]})
            daily = (a.c.pct_change() - b.c.pct_change()).abs()
            opening = (a.o / a.c - b.o / b.c).abs()
            growth = (a.c.iloc[-1] / a.c.iloc[0]) / (b.c.iloc[-1] / b.c.iloc[0]) - 1
            far = (daily > plan.DATA_DAY_TOLERANCE).mean()
            far_open = (opening > plan.DATA_DAY_TOLERANCE).mean()
            good = (far <= plan.DATA_DAYS_OFF and far_open <= plan.DATA_DAYS_OFF
                    and abs(growth) <= plan.DATA_GROWTH_TOLERANCE)
            ok &= good
            lines.append(f"  {'PASS' if good else 'FAIL'}  {s:<4} days off: closes {far:.2%}, "
                         f"opens {far_open:.2%}; six-year growth differs {growth:+.2%}")
        rule = (plan.ROTATION_LOOKBACK, plan.ROTATION_AVERAGE, plan.ROTATION_HOLD)
        sectors = [s for s in symbols if s != plan.BENCHMARK]
        mine, other = (
            {p.dates[i]: set(c) for i, c in choose(
                DailyPrices(p.dates, {s: p.open[s] for s in sectors},
                            {s: p.close[s] for s in sectors}), first, *rule).items()}
            for p in (ours, theirs))
        shared = sorted(set(mine) & set(other))
        lines.append(f"  Same monthly picks: {sum(mine[d] == other[d] for d in shared)}"
                     f" of {len(shared)} (information only)")
    lines.append("Before 2016:")
    early = [d for d in ours.dates if d.year < 2016]
    per_year = {y: sum(d.year == y for d in early) for y in range(1999, 2016)}
    full = all(247 <= n <= 254 for n in per_year.values())
    gaps = [f"{a} to {b}" for a, b in zip(early, early[1:]) if (b - a).days > 4]
    lines += [f"  {'PASS' if full else 'FAIL'}  every year has 247 to 254 trading days",
              f"  Gaps longer than 4 days: {', '.join(gaps) or 'none'}"]
    ok &= full
    for s in symbols:
        f = _frame(s, folder)
        f = f[f.index < "2016"]
        outside = int(((f.open > f.high * 1.0001) | (f.open < f.low * 0.9999)
                       | (f.close > f.high * 1.0001) | (f.close < f.low * 0.9999)).sum())
        moves = f["adjClose"].pct_change()
        big = [f"{d} {m:+.0%}" for d, m in moves[moves.abs() > 0.12].items()]
        paid = f[f.divCash > 0].index.str[:4]
        missing = [str(y) for y in range(1999, 2016) if str(y) not in set(paid)]
        lines.append(f"  {s:<4} from {f.index[0]}; prices outside the day's range {outside}; "
                     f"years without dividends: {' '.join(missing) or 'none'}; "
                     f"moves over 12%: {', '.join(big) or 'none'}")
    lines.append(f"Data check: {'PASS' if ok else 'FAIL'}")
    return "\n".join(lines)
