"""Run one period and group at both cost levels and write the report."""

from __future__ import annotations

import csv
import random
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from ..config import PROJECT_ROOT, ConfigError, Settings
from ..scheduler import Session
from . import plan
from .compare import (
    bar_index,
    buy_and_hold,
    max_drawdown,
    random_averages,
    random_pool,
    simulate_trade,
)
from .history import HISTORY, CachedCalendar, SymbolHistory, completeness, load
from .replay import Replay, Trade, replay, sessions_between
from .uptrend import load_closes, uptrend_days

RESULTS = PROJECT_ROOT / "data" / "backtests"


@dataclass
class Summary:
    trades: int
    net_profit: float
    net_average: float  # per trade, after slippage and fees
    text: list[str]


def net_return(trade: Trade) -> float:
    fee = float(plan.FEES_PER_SALE / (trade.qty * trade.entry_price))
    return trade.gross_return - fee


def run(settings: Settings, period: str, group: str, folder: Path = HISTORY,
        results: Path = RESULTS, uptrend: bool = False) -> str:
    name = f"{period}-{'uptrend' if uptrend else group}"
    output = results / f"{name}.txt"
    if period == "final" and output.exists():
        raise ConfigError(f"the final exam for {group} was already taken; see {output}")
    first, last = plan.PERIODS[period]
    symbols = plan.GROUPS[group]
    calendar = CachedCalendar.load(folder)
    sessions = sessions_between(calendar, first, last)
    names = dict.fromkeys([*symbols, plan.BENCHMARK])
    everything = {s: load(s, first, last, folder) for s in names}
    histories = {s: everything[s] for s in symbols}
    entry_days, percentile, rule = None, plan.RANDOM_PERCENTILE, ""
    if uptrend:
        n, percentile = plan.UPTREND_AVERAGE, plan.UPTREND_PERCENTILE
        entry_days = {s: uptrend_days(load_closes(s, sessions, folder), n) for s in symbols}
        sessions = sessions[n - 1:]  # the first one only supplies warm-up bars
        rule = f", only above the {n}-day average"

    lines = [f"=== Backtest: {period} period, {group} group{rule} ===",
             f"{sessions[1].date} to {sessions[-1].date}, {len(sessions) - 1} sessions",
             f"Symbols: {', '.join(symbols)}", "", "Data (5-minute bars present / expected):"]
    for symbol in symbols:
        present, expected = completeness(histories[symbol], sessions)
        lines.append(f"  {symbol:<5} {present} / {expected} ({present / expected:.2%})")
    if entry_days:
        share = ", ".join(f"{s} {len(d) / (len(sessions) - 1):.0%}" for s, d in entry_days.items())
        lines += ["", f"Days in an uptrend: {share}"]

    # The cost levels are independent, so each gets its own process.
    with ProcessPoolExecutor(len(plan.SLIPPAGE_BPS)) as pool:
        jobs = {
            level: pool.submit(_checked_replay, settings, histories, calendar, sessions, slippage,
                               entry_days)
            for level, slippage in plan.SLIPPAGE_BPS.items()
        }
        replays = {level: job.result() for level, job in jobs.items()}

    summaries = {}
    for level, result in replays.items():
        summaries[level] = _summarize(result, sessions, settings, level)
        lines += ["", *summaries[level].text]
        if level == "base":
            base = result
            results.mkdir(parents=True, exist_ok=True)
            _write_trades(result.trades, results / f"{name}-trades.csv")

    beaten = None
    if base.trades:
        beaten, text = _against_random(base, histories, sessions, settings, entry_days)
        lines += ["", *text]
    lines += ["", *_benchmarks(histories, everything[plan.BENCHMARK], sessions, settings)]
    lines += ["", *_verdict(summaries, beaten, percentile)]
    report = "\n".join(lines) + "\n"
    output.write_text(report, encoding="utf-8")
    return report


def _checked_replay(
    settings: Settings, histories: dict[str, SymbolHistory], calendar: CachedCalendar,
    sessions: Sequence[Session], slippage: Decimal, entry_days: dict[str, set[date]] | None = None,
) -> Replay:
    result = replay(settings, histories, calendar, sessions, slippage, entry_days=entry_days)
    check_against_second_implementation(result, histories, calendar, settings, slippage)
    return result


def check_against_second_implementation(
    result: Replay, histories: dict[str, SymbolHistory], calendar: CachedCalendar,
    settings: Settings, slippage: Decimal,
) -> None:
    for trade in result.trades:
        session = calendar.session(trade.entered.date())
        bars = histories[trade.symbol].days[session.date]
        if trade.exited.date() != session.date or trade.signal_at == session.open:
            continue  # held overnight, or signalled by yesterday's last bar
        expected = simulate_trade(bars, bar_index(bars, trade.signal_at), session, settings,
                                  float(slippage))
        actual = float(trade.entry_price), float(trade.exit_price)
        if expected is None or max(abs(a - b) for a, b in zip(expected, actual)) > 0.0002:
            raise RuntimeError(f"engine and checker disagree on {trade}: {expected}")


def _summarize(
    result: Replay, sessions: Sequence[Session], settings: Settings, level: str
) -> Summary:
    start = float(settings.risk.initial_allocation)
    trades = result.trades
    fees = float(plan.FEES_PER_SALE) * len(trades)
    profit = float(result.equity[-1][1]) - start - fees
    lines = [f"--- {level} costs: {plan.SLIPPAGE_BPS[level]} bps slippage per side, "
             f"${plan.FEES_PER_SALE} fees per sale ---",
             f"Trades             : {len(trades)}"]
    if not trades:
        return Summary(0, profit, 0.0, [*lines, "No trades, so there is nothing to measure."])

    returns = [net_return(t) for t in trades]
    wins, losses = [r for r in returns if r > 0], [r for r in returns if r <= 0]
    average = sum(returns) / len(returns)
    low, high = _interval(trades, returns)

    sales = Counter(t.exited.date() for t in trades)
    curve, paid = [], 0.0
    for day, value in result.equity:
        paid += sales[day] * float(plan.FEES_PER_SALE)
        curve.append(float(value) - paid)
    held = sum((t.exited - t.entered).total_seconds() for t in trades)
    open_time = sum((s.close - s.open).total_seconds() for s in sessions[1:])
    reasons = Counter(t.exit_reason for t in trades)
    lines += [
        f"Net result on $200 : ${profit:+.2f} ({profit / start:+.1%})",
        f"Worst drawdown     : {max_drawdown(curve):.1%}",
        f"Average per trade  : {average:+.3%} (90% range {low:+.3%} to {high:+.3%})",
        f"Win rate           : {len(wins) / len(trades):.0%}, "
        f"average win {_mean(wins):+.2%}, average loss {_mean(losses):+.2%}",
        f"Exits              : {', '.join(f'{k} {v}' for k, v in reasons.most_common())}",
        f"Time holding       : {held / open_time:.1%} of market hours (sum over positions)",
        f"By symbol          : {_by_symbol(trades, returns)}",
        f"By year            : {_by_year(trades, returns)}",
        f"Risk events        : {dict(sorted(result.events.items())) or 'none'}",
    ]
    if result.still_held:
        lines.append(f"WARNING still held at the end: {result.still_held}")
    return Summary(len(trades), profit, average, lines)


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _interval(trades: Sequence[Trade], returns: Sequence[float]) -> tuple[float, float]:
    """Bootstrap over days, because trades on the same day tend to move together."""
    days: dict[object, list[float]] = {}
    for trade, value in zip(trades, returns):
        days.setdefault(trade.entered.date(), []).append(value)
    groups, rng, means = list(days.values()), random.Random("interval"), []
    for _ in range(2000):
        sample = [v for g in rng.choices(groups, k=len(groups)) for v in g]
        means.append(_mean(sample))
    means.sort()
    return means[100], means[1899]


def _by_symbol(trades: Sequence[Trade], returns: Sequence[float]) -> str:
    groups: dict[str, list[float]] = {}
    for trade, value in zip(trades, returns):
        groups.setdefault(trade.symbol, []).append(value)
    return ", ".join(f"{k} {len(v)} ({_mean(v):+.2%})" for k, v in sorted(groups.items()))


def _by_year(trades: Sequence[Trade], returns: Sequence[float]) -> str:
    groups: dict[int, list[float]] = {}
    for trade, value in zip(trades, returns):
        groups.setdefault(trade.entered.year, []).append(value)
    return ", ".join(f"{k} {len(v)} ({_mean(v):+.2%})" for k, v in sorted(groups.items()))


def _against_random(
    result: Replay, histories: dict[str, SymbolHistory], sessions: Sequence[Session],
    settings: Settings, entry_days: dict[str, set[date]] | None = None,
) -> tuple[float, list[str]]:
    symbols = [t.symbol for t in result.trades]

    def allowed(symbol: str) -> list[Session]:
        return [s for s in sessions[1:] if entry_days is None or s.date in entry_days[symbol]]

    pools = {
        s: random_pool(histories[s], allowed(s), settings, float(plan.SLIPPAGE_BPS["base"]),
                       plan.RANDOM_POOL_PER_SYMBOL, f"pool-{s}")
        for s in sorted(set(symbols))
    }
    averages = random_averages(pools, symbols, plan.RANDOM_SETS, "sets")
    actual = _mean([t.gross_return for t in result.trades])
    beaten = 100 * sum(a < actual for a in averages) / len(averages)
    return beaten, [
        "--- Random entries, same symbols and exits, base slippage (before fees) ---",
        f"Strategy average   : {actual:+.3%} per trade",
        f"Random average     : {_mean(averages):+.3%} "
        f"(middle 90%: {averages[len(averages) // 20]:+.3%} to "
        f"{averages[-len(averages) // 20]:+.3%})",
        f"Strategy beats     : {beaten:.1f}% of {len(averages)} random sets",
    ]


def _benchmarks(
    histories: dict[str, SymbolHistory], spy: SymbolHistory, sessions: Sequence[Session],
    settings: Settings,
) -> list[str]:
    start = float(settings.risk.initial_allocation)
    lines = ["--- Buy and hold $200, fully invested, dividends included ---"]
    for name, members in (("this group", list(histories.values())), (spy.symbol, [spy])):
        values = [v for _, v in buy_and_hold(members, sessions, start)]
        lines.append(f"{name:<19}: ${values[-1] - start:+.2f} ({values[-1] / start - 1:+.1%}), "
                     f"worst drawdown {max_drawdown(values):.1%}")
    return lines


def _verdict(summaries: dict[str, Summary], beaten: float | None, percentile: int
) -> list[str]:
    base, harsh = summaries["base"], summaries["harsh"]
    marks = [
        (f"at least {plan.MIN_TRADES} trades", base.trades >= plan.MIN_TRADES),
        ("makes money after base costs", base.trades > 0 and base.net_profit > 0),
        ("makes money after harsh costs", harsh.trades > 0 and harsh.net_profit > 0),
        (f"beats {percentile}% of random entry sets",
         beaten is not None and beaten >= percentile),
    ]
    return ["--- Pass marks, fixed in advance ---",
            *(f"  {'PASS' if ok else 'FAIL'}  {name}" for name, ok in marks),
            f"Overall: {'PASS' if all(ok for _, ok in marks) else 'FAIL'}"]


def _write_trades(trades: Sequence[Trade], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["symbol", "signal_at", "entered", "exited", "qty", "entry_price",
                         "exit_price", "exit_reason", "net_return"])
        for t in trades:
            writer.writerow([t.symbol, t.signal_at.isoformat(), t.entered.isoformat(),
                             t.exited.isoformat(), t.qty, t.entry_price, t.exit_price,
                             t.exit_reason, f"{net_return(t):.6f}"])
