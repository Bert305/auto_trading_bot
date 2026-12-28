"""Monthly sector rotation, tested on daily prices.

At the close of each month's last session, rank the symbols by total return and
keep the best few that are above their own moving average. Trades happen later:
sales at the next session's open, purchases one session after that, because
sale proceeds take a day to settle. Dividends are included through adjusted
prices, and uninvested cash earns nothing.

This does not use TradingEngine, which trades within a single day.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

from ..config import PROJECT_ROOT, ConfigError, RiskConfig, Settings
from . import plan
from .compare import max_drawdown
from .history import HISTORY, _daily_path, _path

RESULTS = PROJECT_ROOT / "data" / "backtests"
Picks = dict[int, list[str]]  # day number of the signal -> symbols, best first


@dataclass
class DailyPrices:
    dates: list[date]
    open: dict[str, list[float]]  # both adjusted for splits and dividends
    close: dict[str, list[float]]


@dataclass
class Result:
    dates: list[date]
    equity: list[float]
    purchases: int
    sales: int
    closed_returns: list[float]  # per finished position, after costs


def load_daily(symbols: Sequence[str], last: date, folder: Path = HISTORY) -> DailyPrices:
    opens, closes = {}, {}
    for symbol in symbols:
        if not _daily_path(folder, symbol).exists():
            raise ConfigError("no price history yet; run 'backtest download' first")
        daily = pd.read_csv(_daily_path(folder, symbol)).set_index("date")
        daily = daily[daily.index <= last.isoformat()]
        first_bars = []
        for year in sorted({d[:4] for d in daily.index}):
            bars = pd.read_csv(_path(folder, symbol, int(year)), usecols=["start", "open"])
            first_bars.append(bars.groupby(bars["start"].str[:10])["open"].first())
        raw_open = pd.concat(first_bars).reindex(daily.index)
        opens[symbol] = raw_open * daily["total"] / daily["raw"]
        closes[symbol] = daily["total"]
    open_table, close_table = pd.DataFrame(opens), pd.DataFrame(closes)
    if open_table.isna().any().any() or close_table.isna().any().any():
        raise ConfigError("daily prices have gaps; download the history again")
    return DailyPrices(
        [date.fromisoformat(d) for d in close_table.index],
        {s: open_table[s].tolist() for s in symbols},
        {s: close_table[s].tolist() for s in symbols},
    )


def month_ends(dates: Sequence[date]) -> list[int]:
    """Last session of each month. The final, possibly unfinished, one is left out."""
    return [i for i in range(len(dates) - 1) if dates[i].month != dates[i + 1].month]


def choose(
    prices: DailyPrices, first: date, lookback: int, average: int, hold: int
) -> Picks:
    """Uses only closes up to and including each signal day."""
    picks: Picks = {}
    for i in month_ends(prices.dates):
        if i < max(lookback, average - 1) or prices.dates[i + 1] < first:
            continue
        scores = {}
        for symbol, close in prices.close.items():
            if close[i] > sum(close[i - average + 1 : i + 1]) / average:
                scores[symbol] = close[i] / close[i - lookback] - 1
        picks[i] = sorted(scores, key=lambda s: (-scores[s], s))[:hold]
    return picks


def simulate(
    prices: DailyPrices, picks: Picks, cfg: RiskConfig, slippage_bps: float, fee: float
) -> Result:
    start, slip = min(picks) + 1, slippage_bps / 10_000
    cash, size, reserve = (
        float(v) for v in (cfg.initial_allocation, cfg.max_position, cfg.min_cash_reserve)
    )
    units: dict[str, float] = {}
    cost: dict[str, float] = {}
    result = Result([], [], 0, 0, [])
    for i in range(start, len(prices.dates)):
        if i - 1 in picks:
            for symbol in [s for s in units if s not in picks[i - 1]]:
                proceeds = units.pop(symbol) * prices.open[symbol][i] * (1 - slip) - fee
                result.closed_returns.append(proceeds / cost.pop(symbol) - 1)
                cash += proceeds
                result.sales += 1
        if i - 2 in picks:
            for symbol in picks[i - 2]:
                budget = min(size, cash - reserve)
                if symbol in units or budget < float(cfg.min_order_notional):
                    continue
                units[symbol] = budget / (prices.open[symbol][i] * (1 + slip))
                cost[symbol] = budget
                cash -= budget
                result.purchases += 1
        result.dates.append(prices.dates[i])
        result.equity.append(cash + sum(u * prices.close[s][i] for s, u in units.items()))
    return result


def hold_all(prices: DailyPrices, symbols: Sequence[str], start: int, cfg: RiskConfig,
             hold: int) -> Result:
    """The same money at work, split evenly and never touched. No costs charged."""
    total = float(cfg.initial_allocation)
    invested = min(hold * float(cfg.max_position), total - float(cfg.min_cash_reserve))
    each = {s: invested / len(symbols) / prices.open[s][start] for s in symbols}
    days = range(start, len(prices.dates))
    equity = [total - invested + sum(u * prices.close[s][i] for s, u in each.items())
              for i in days]
    return Result([prices.dates[i] for i in days], equity, len(symbols), 0, [])


def return_per_risk(result: Result, start_value: float) -> float:
    """Yearly Sharpe ratio from monthly changes, counting cash as earning zero."""
    ends = [result.equity[i] for i in month_ends(result.dates)] + [result.equity[-1]]
    changes = [b / a - 1 for a, b in zip([start_value, *ends], ends)]
    mean = sum(changes) / len(changes)
    spread = math.sqrt(sum((c - mean) ** 2 for c in changes) / (len(changes) - 1))
    return mean / spread * math.sqrt(12) if spread else 0.0


def beats_random(prices: DailyPrices, picks: Picks, cfg: RiskConfig, sets: int) -> float:
    """Share of random monthly picks, holding as many symbols, that do worse.

    Without costs on either side: random picks change more often, and charging
    them for that would flatter the strategy.
    """
    rng, symbols = random.Random("rotation"), list(prices.close)
    actual = simulate(prices, picks, cfg, 0, 0).equity[-1]
    worse = 0
    for _ in range(sets):
        guess = {i: rng.sample(symbols, len(chosen)) for i, chosen in picks.items()}
        worse += simulate(prices, guess, cfg, 0, 0).equity[-1] < actual
    return 100 * worse / sets


def run(settings: Settings, period: str, folder: Path = HISTORY, results: Path = RESULTS) -> str:
    output = results / f"{period}-rotation.txt"
    if period in ("final", "earlier") and output.exists():
        raise ConfigError(f"this one-time rotation test was already run; see {output}")
    symbols, cfg = plan.GROUPS[plan.ROTATION_GROUP], settings.risk
    if period == "earlier":
        from . import tiingo  # it imports this module

        first, last = plan.EARLIER
        prices = tiingo.load(symbols, last, folder / "tiingo")
        benchmark = tiingo.load([plan.BENCHMARK], last, folder / "tiingo")
        if prices.dates != benchmark.dates:
            raise ConfigError("the sector funds and SPY have different trading days")
    else:
        first, last = plan.PERIODS[period]
        prices = load_daily(symbols, last, folder)
        benchmark = load_daily([plan.BENCHMARK], last, folder)
    fee = float(plan.FEES_PER_SALE)
    start_value = float(cfg.initial_allocation)

    main = (plan.ROTATION_LOOKBACK, plan.ROTATION_AVERAGE, plan.ROTATION_HOLD)
    picks = choose(prices, first, *main)
    begin = min(picks) + 1
    runs = {
        level: simulate(prices, picks, cfg, float(bps), fee)
        for level, bps in plan.SLIPPAGE_BPS.items()
    }
    everything = hold_all(prices, symbols, begin, cfg, plan.ROTATION_HOLD)
    spy = hold_all(benchmark, [plan.BENCHMARK], begin, cfg, plan.ROTATION_HOLD)

    def row(name: str, r: Result) -> str:
        gain = r.equity[-1] - start_value
        return (f"  {name:<28} ${gain:+8.2f} ({gain / start_value:+6.1%})   "
                f"{max_drawdown([start_value, *r.equity]):6.1%}   "
                f"{return_per_risk(r, start_value):5.2f}")

    base = runs["base"]
    closed = base.closed_returns
    wins = sum(r > 0 for r in closed)
    held = [len(p) for p in picks.values()]
    beaten = beats_random(prices, picks, cfg, plan.RANDOM_SETS)
    lines = [
        f"=== Backtest: {period} period, monthly sector rotation ===",
        f"{base.dates[0]} to {base.dates[-1]}, {len(picks)} monthly decisions",
        f"Rule: top {main[2]} of {len(symbols)} by {main[0]}-session return, "
        f"if above the {main[1]}-session average",
        "", f"  {'':<28} {'Result on $200':<19}  Worst    Return",
        f"  {'':<28} {'':<19}  drop     per risk",
        row("Rotation, base costs", base), row("Rotation, harsh costs", runs["harsh"]),
        row("Hold all nine, same money", everything), row("Hold SPY, same money", spy), "",
        f"Purchases {base.purchases}, sales {base.sales}, months fully in cash {held.count(0)}, "
        f"average positions wanted {sum(held) / len(held):.1f}",
        f"Finished positions: {len(closed)}, {wins} made money"
        + (f", average {sum(closed) / len(closed):+.2%}" if closed else ""),
        f"Beats {beaten:.1f}% of {plan.RANDOM_SETS} random monthly picks (no costs on either side)",
        "", "Nearby settings, base costs (a fragility check, not a menu):",
    ]
    for neighbor in plan.ROTATION_NEIGHBORS:
        other = simulate(prices, choose(prices, first, *neighbor), cfg,
                         float(plan.SLIPPAGE_BPS["base"]), fee)
        lines.append(row("{} / {} / top {}".format(*neighbor), other))
    lines.append("  (top 4 can still buy only what the cash reserve allows)")

    def risk(r: Result) -> float:
        return max_drawdown([start_value, *r.equity])

    marks = [
        ("makes money after harsh costs", runs["harsh"].equity[-1] > start_value),
        ("more return per risk than holding all nine",
         return_per_risk(base, start_value) > return_per_risk(everything, start_value)),
        ("smaller worst drop than holding all nine", risk(base) < risk(everything)),
        (f"beats {plan.RANDOM_PERCENTILE}% of random monthly picks",
         beaten >= plan.RANDOM_PERCENTILE),
    ]
    lines += ["", "--- Pass marks, fixed in advance ---",
              *(f"  {'PASS' if ok else 'FAIL'}  {name}" for name, ok in marks),
              f"Overall: {'PASS' if all(ok for _, ok in marks) else 'FAIL'}"]
    report = "\n".join(lines) + "\n"
    results.mkdir(parents=True, exist_ok=True)
    output.write_text(report, encoding="utf-8")
    return report
