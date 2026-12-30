"""Machine learning entries, tested walk-forward. Research only: the bot never loads this.

"Walk-forward" copies real life: learn from the past, trade the next quarter,
add that quarter to the lessons, and repeat.
"""

from __future__ import annotations

import csv
import math
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from statistics import fmean, pstdev

import pandas as pd

from ..config import ConfigError, Settings
from ..models import Bar
from ..scheduler import Session
from . import plan
from .compare import max_drawdown, random_averages, trade_path
from .history import HISTORY, CachedCalendar, SymbolHistory, load
from .replay import sessions_between
from .uptrend import load_closes

WARMUP_DAYS = 50
SLOT = timedelta(minutes=30)
FEE = float(plan.FEES_PER_SALE / plan.LEARN_POSITION)
WORKERS = 4
FEATURES = [
    "since_open", "last_5m", "last_15m", "last_30m", "last_60m", "below_high", "above_low",
    "vs_vwap", "below_20bar_high", "volatility_5m", "volume_vs_yesterday", "minutes_open",
    "gap", "yesterday", "vs_20day", "vs_50day", "volatility_20day", "spy_since_open",
    "spy_last_30m",
]


def features(
    today: Sequence[Bar], yesterday: Sequence[Bar], closes: Sequence[float],
    spy_today: Sequence[Bar],
) -> list[float]:
    """Facts known when the last bar in `today` ends. `closes` end with yesterday's."""
    price = float(today[-1].close)
    recent = [float(b.close) for b in (*yesterday, *today)][-79:]
    steps = [math.log(b / a) for a, b in zip(recent, recent[1:])]
    volume = sum(b.volume for b in today)
    paid = sum((float(b.high) + float(b.low) + float(b.close)) / 3 * b.volume for b in today)
    before = sum(b.volume for b in yesterday[: len(today)])
    daily = [math.log(b / a) for a, b in zip(closes[-21:], closes[-20:])]
    highs = [float(b.high) for b in (*yesterday, *today)][-21:-1]

    def back(bars: Sequence[float], n: int) -> float:
        return bars[-1] / bars[-1 - n] - 1

    spy = [float(spy_today[0].open), *(float(b.close) for b in spy_today)]
    return [
        price / float(today[0].open) - 1,
        back(recent, 1), back(recent, 3), back(recent, 6), back(recent, 12),
        price / max(float(b.high) for b in today) - 1,
        price / min(float(b.low) for b in today) - 1,
        price / (paid / volume) - 1 if volume else 0.0,
        price / max(highs) - 1,
        pstdev(steps),
        volume / before if before else 1.0,
        len(today) * 5.0,
        float(today[0].open) / float(yesterday[-1].close) - 1,
        closes[-1] / closes[-2] - 1,
        closes[-1] / fmean(closes[-20:]) - 1,
        closes[-1] / fmean(closes[-50:]) - 1,
        pstdev(daily),
        spy[-1] / spy[0] - 1,
        back(spy, 6),
    ]


def examples(
    history: SymbolHistory, spy: SymbolHistory, closes: Sequence[tuple[date, float]],
    sessions: Sequence[Session], settings: Settings,
) -> pd.DataFrame:
    """One row per half hour: the features, and how a purchase then turned out."""
    cutoff = timedelta(minutes=settings.risk.no_entry_last_minutes)
    values, rows = [c for _, c in closes], []
    for n in range(WARMUP_DAYS, len(sessions)):
        session = sessions[n]
        both = history.with_warmup(sessions[n - 1].date, session.date)
        yesterday = [b for b in both if b.start < session.open]
        today = history.days.get(session.date, [])
        spy_today = spy.days.get(session.date, [])
        if len(yesterday) < 24:
            continue
        for i, bar in enumerate(today):
            if (bar.end - session.open) % SLOT or bar.end >= session.close - cutoff:
                continue
            spy_known = [b for b in spy_today if b.end <= bar.end]
            if len(spy_known) < 6:
                continue
            row = [history.symbol, session.date, bar.end,
                   *features(today[: i + 1], yesterday, values[:n], spy_known)]
            for slippage in plan.SLIPPAGE_BPS.values():
                path = trade_path(today, i, session, settings, float(slippage))
                row += ([math.nan, math.nan, pd.NaT] if path is None
                        else [path[0], path[1] / path[0] - 1 - FEE, today[path[2]].end])
            rows.append(row)
    outcome = [f"{name}_{level}" for level in plan.SLIPPAGE_BPS
               for name in ("entry", "net", "exited")]
    return pd.DataFrame(rows, columns=["symbol", "day", "at", *FEATURES, *outcome])


def walk_forward(data: pd.DataFrame, first_trade: date, settings: dict) -> pd.DataFrame:
    """The rows from `first_trade` on, each with a guess made without seeing its quarter."""
    try:
        from sklearn.ensemble import HistGradientBoostingRegressor
    except ImportError:
        raise ConfigError('scikit-learn is missing; run: pip install -e ".[ml]"') from None
    quarter = data["day"].map(lambda d: (d.year, (d.month - 1) // 3))
    parts = []
    for q in sorted(set(quarter[data["day"] >= first_trade])):
        past = data[(quarter < q) & data["net_base"].notna()]
        model = HistGradientBoostingRegressor(**settings)
        model.fit(past[FEATURES].to_numpy(), past["net_base"].to_numpy())
        now = data[quarter == q].copy()
        now["guess"] = model.predict(now[FEATURES].to_numpy())
        parts.append(now)
    return pd.concat(parts)


def choose(scored: pd.DataFrame, settings: Settings, level: str) -> pd.DataFrame:
    """Apply the bot's limits: entries per day, open positions, one per symbol."""
    risk, taken = settings.risk, []
    wanted = scored[scored["guess"] > 0].sort_values(
        ["at", "guess"], ascending=[True, False], kind="stable")
    day, entries, open_until = None, 0, {}
    for row in wanted.itertuples():
        if row.day != day:
            day, entries, open_until = row.day, 0, {}
        open_until = {s: t for s, t in open_until.items() if t > row.at}
        if (entries >= risk.max_entries_per_day or row.symbol in open_until
                or len(open_until) >= risk.max_open_positions):
            continue
        entries += 1  # an order that never fills still uses one up
        exited = getattr(row, f"exited_{level}")
        if not pd.isna(exited):
            open_until[row.symbol] = exited
            taken.append(row.Index)
    return scored.loc[taken]


_shared: dict = {}


def _start(settings: Settings, folder: Path, first: date, last: date) -> None:
    sessions = sessions_between(CachedCalendar.load(folder), first, last)
    _shared.update(settings=settings, folder=folder, first=first, last=last, sessions=sessions,
                   spy=load(plan.BENCHMARK, first, last, folder))


def _symbol_examples(symbol: str) -> pd.DataFrame:
    s = _shared
    return examples(load(symbol, s["first"], s["last"], s["folder"]), s["spy"],
                    load_closes(symbol, s["sessions"], s["folder"]), s["sessions"], s["settings"])


def run(settings: Settings, results: Path, folder: Path = HISTORY) -> str:
    first, last = plan.PERIODS["develop"]
    symbols = list(dict.fromkeys(s for group in plan.GROUPS.values() for s in group))
    with ProcessPoolExecutor(WORKERS, initializer=_start,
                             initargs=(settings, folder, first, last)) as pool:
        data = pd.concat(pool.map(_symbol_examples, symbols), ignore_index=True)
    scored = walk_forward(data, plan.LEARN_FIRST_TRADE, plan.LEARN_SETTINGS)
    scored = scored[scored["symbol"].isin(plan.GROUPS[plan.LEARN_GROUP])]
    taken = {level: choose(scored, settings, level) for level in plan.SLIPPAGE_BPS}
    results.mkdir(parents=True, exist_ok=True)
    _write_trades(taken["base"], results / "develop-learn-trades.csv")
    text = _report(data, scored, taken, float(settings.risk.initial_allocation))
    (results / "develop-learn.txt").write_text(text, encoding="utf-8")
    return text


def _report(
    data: pd.DataFrame, scored: pd.DataFrame, taken: dict[str, pd.DataFrame], start: float
) -> str:
    size, profit = float(plan.LEARN_POSITION), {}
    lines = ["=== Backtest: develop period, machine learning entries ===",
             f"Trades from {scored['day'].min()} to {scored['day'].max()}, retrained every quarter",
             f"Examples: {len(data)} from {data['symbol'].nunique()} symbols"]
    for level, trades in taken.items():
        net = trades[f"net_{level}"]
        profit[level] = size * float(net.sum())
        lines += ["", f"--- {level} costs: {plan.SLIPPAGE_BPS[level]} bps slippage per side, "
                      f"${plan.FEES_PER_SALE} fees per sale ---", f"Trades             : {len(net)}"]
        if net.empty:
            continue
        curve = [start, *(start + size * net.to_numpy().cumsum())]
        lines += [
            f"Net result on $200 : ${profit[level]:+.2f} ({profit[level] / start:+.1%}), "
            f"always ${size:.0f} per trade",
            f"Worst drawdown     : {max_drawdown(curve):.1%}",
            f"Average per trade  : {net.mean():+.3%}",
            f"Win rate           : {(net > 0).mean():.0%}",
            f"By symbol          : {_groups(net, trades['symbol'])}",
            f"By year            : {_groups(net, trades['day'].map(lambda d: d.year))}",
        ]

    known = scored[scored["net_base"].notna()]
    lines += ["", "--- Did it learn? Match between its guesses and what happened ---",
              "(1 is perfect, 0 is no better than chance)"]
    for year, rows in known.groupby(known["day"].map(lambda d: d.year)):
        match = rows["guess"].rank().corr(rows["net_base"].rank())
        lines.append(f"  {year}: {match:+.3f}")

    beaten, base = None, taken["base"]
    if len(base):
        pools = {s: rows["net_base"].tolist() for s, rows in known.groupby("symbol")}
        averages = random_averages(pools, base["symbol"].tolist(), plan.RANDOM_SETS, "learn")
        beaten = 100 * sum(a < base["net_base"].mean() for a in averages) / len(averages)
        lines += ["", "--- Random entries, same symbols, years, exits and base costs ---",
                  f"Random average     : {fmean(averages):+.3%}",
                  f"Model beats        : {beaten:.1f}% of {len(averages)} random sets"]
    marks = [
        (f"at least {plan.MIN_TRADES} trades", len(base) >= plan.MIN_TRADES),
        ("makes money after base costs", profit["base"] > 0),
        ("makes money after harsh costs", profit["harsh"] > 0),
        (f"beats {plan.LEARN_PERCENTILE}% of random entry sets",
         beaten is not None and beaten >= plan.LEARN_PERCENTILE),
    ]
    lines += ["", "--- Pass marks, fixed in advance ---",
              *(f"  {'PASS' if ok else 'FAIL'}  {name}" for name, ok in marks),
              f"Overall: {'PASS' if all(ok for _, ok in marks) else 'FAIL'}"]
    return "\n".join(lines) + "\n"


def _groups(net: pd.Series, keys: pd.Series) -> str:
    return ", ".join(f"{k} {len(v)} ({v.mean():+.2%})" for k, v in net.groupby(keys))


def _write_trades(trades: pd.DataFrame, path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["symbol", "signal_at", "exited", "qty", "entry_price", "net_return"])
        for t in trades.itertuples():
            writer.writerow([t.symbol, t.at.isoformat(), t.exited_base.isoformat(),
                             f"{float(plan.LEARN_POSITION) / t.entry_base:.6f}", t.entry_base,
                             f"{t.net_base:.6f}"])
