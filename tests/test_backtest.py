"""The backtester, on invented prices. No network and no downloaded data."""

import json
import random
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction

import pandas as pd
import pytest
from conftest import DIP, FIVE

from trading_bot import main as cli
from trading_bot.backtest import history, plan, report
from trading_bot.backtest.compare import buy_and_hold, max_drawdown, simulate_trade
from trading_bot.backtest.history import CachedCalendar, SymbolHistory, split_factors
from trading_bot.backtest.replay import may_signal, replay
from trading_bot.backtest.uptrend import uptrend_days
from trading_bot.config import ConfigError
from trading_bot.market_data import make_bars
from trading_bot.models import Bar
from trading_bot.scheduler import StaticNyseCalendar

CAL = StaticNyseCalendar()
ALL = [s for i in range(80) if (s := CAL.session(date(2026, 6, 1) + timedelta(days=i)))]
SESSIONS = ALL[:40]  # the calendar runs longer, for settlement dates
CALENDAR = CachedCalendar(ALL)


def day_bars(session, closes, symbol="X"):
    closes = [D(c) for c in closes]
    return make_bars(symbol, session.open, closes + [closes[-1]] * (78 - len(closes)), FIVE)


def make_history(days, symbol="X", splits=None):
    return SymbolHistory(symbol, days, splits or {}, {})


def wild_history(symbol, seed, sessions):
    """Random but repeatable prices, jumpy enough to trade often."""
    rng, days = random.Random(seed), {}
    price = 100.0
    for session in sessions:
        bars = []
        for i in range(78):
            open_ = price * (1 + rng.gauss(0, 0.001))
            price = open_ * (1 + rng.gauss(0, 0.009))
            high = max(open_, price) * (1 + abs(rng.gauss(0, 0.002)))
            low = min(open_, price) * (1 - abs(rng.gauss(0, 0.002)))
            o, h, low, c = (D(f"{v:.2f}") for v in (open_, high, low, price))
            bars.append(Bar(symbol, session.open + i * FIVE, FIVE, o, h, low, c, 1000))
        days[session.date] = bars
    return make_history(days, symbol)


def run(settings, histories, sessions=SESSIONS, slippage=D(5), **kwargs):
    return replay(settings, {h.symbol: h for h in histories}, CALENDAR, sessions, slippage, **kwargs)


def test_stop_protects_within_the_entry_bar(settings):
    first, second = SESSIONS[:2]
    bars = day_bars(second, [*DIP, "96"])
    entry_bar = replace(bars[5], low=D("90"))  # opens at 96, then plunges and recovers
    bars[5] = entry_bar
    result = run(settings, [make_history({first.date: day_bars(first, ["100"]),
                                          second.date: bars})], SESSIONS[:2], D(0))
    trade, = result.trades
    assert (trade.entry_price, trade.exit_price, trade.exit_reason) == (D("96"), D("94.08"), "stop")
    assert trade.entered == entry_bar.start


def test_gap_through_the_stop_fills_at_the_worse_price(settings):
    first, second = SESSIONS[:2]
    result = run(settings, [make_history({
        first.date: day_bars(first, ["100"]), second.date: day_bars(second, [*DIP, "96", "80"])
    })], SESSIONS[:2], D(0))
    assert result.trades[0].exit_price == 80


def test_positions_are_sold_before_the_close(settings):
    first, second = SESSIONS[:2]
    result = run(settings, [make_history({
        first.date: day_bars(first, ["100"]), second.date: day_bars(second, DIP)})], SESSIONS[:2])
    trade, = result.trades
    assert trade.exit_reason == "end of day" and not result.still_held
    assert trade.exited == second.close - timedelta(minutes=10)


def test_engine_matches_the_second_implementation_on_wild_prices(settings):
    histories = [wild_history(s, s, SESSIONS) for s in ("X", "Y")]
    result = run(settings, histories)
    assert len(result.trades) > 40
    assert {t.exit_reason for t in result.trades} == {"stop", "trailing", "end of day"}
    report.check_against_second_implementation(
        result, {h.symbol: h for h in histories}, CALENDAR, settings, D(5))


def test_second_implementation_check_can_fail(settings):
    histories = [wild_history("X", "X", SESSIONS)]
    result = run(settings, histories)
    result.trades[0] = replace(result.trades[0], exit_price=D(1))
    with pytest.raises(RuntimeError, match="disagree"):
        report.check_against_second_implementation(
            result, {"X": histories[0]}, CALENDAR, settings, D(5))


def test_skipping_quiet_days_changes_nothing(settings):
    calm = {s.date: day_bars(s, ["100"]) for s in SESSIONS[:12]}
    for i in (3, 7):
        calm[SESSIONS[i].date] = day_bars(SESSIONS[i], DIP)
    fast = run(settings, [make_history(calm)], SESSIONS[:12])
    full = run(settings, [make_history(calm)], SESSIONS[:12], skip_quiet_days=False)
    assert fast.trades == full.trades and fast.equity == full.equity
    assert len(fast.trades) == 2 and fast.days_replayed < full.days_replayed == 11


def test_future_prices_never_change_past_trades(settings):
    sessions = SESSIONS[:20]
    original = wild_history("X", "X", sessions)
    changed = dict(original.days)
    for s in sessions[10:]:
        changed[s.date] = day_bars(s, ["50"])
    until = sessions[10].open
    before = [t for t in run(settings, [original], sessions).trades if t.exited < until]
    after = [t for t in run(settings, [make_history(changed)], sessions).trades if t.exited < until]
    assert before == after and before


def test_split_is_not_mistaken_for_a_dip(settings):
    first, second = SESSIONS[:2]
    days = {first.date: day_bars(first, ["400"]), second.date: day_bars(second, ["100"])}
    split = make_history(days, splits={second.date: Fraction(4)})
    assert {b.close for b in split.with_warmup(first.date, second.date)} == {D(100)}
    assert not may_signal(split.with_warmup(first.date, second.date), settings.strategy)
    assert may_signal(make_history(days).with_warmup(first.date, second.date), settings.strategy)


def test_split_factors_ignore_rounding():
    raw, adjusted = [400.0, 402.0, 101.0, 100.0], [100.01, 100.5, 101.0, 100.0]
    assert split_factors(raw, adjusted) == [1, 1, 4, 1]


def test_entry_that_never_reaches_its_limit_is_no_trade(settings):
    bars = day_bars(SESSIONS[0], [*DIP, "97", "98", "99"])
    bars[5] = replace(bars[5], open=D(97), low=D(97))
    assert simulate_trade(bars, 4, SESSIONS[0], settings, 5) is None


def test_uptrend_uses_only_finished_days():
    days = [s.date for s in SESSIONS[:6]]
    closes = list(zip(days, [10.0, 10.0, 13.0, 9.0, 9.0, 99.0]))
    # Day 3 follows a close above its 3-day average; days 4 and 5 follow closes below it.
    assert uptrend_days(closes, 3) == {days[3]}
    changed = [*closes[:5], (days[5], 1.0)]
    assert uptrend_days(changed, 3) == uptrend_days(closes, 3)  # today's close is not used


def test_entries_happen_only_on_allowed_days(settings):
    histories = [wild_history(s, s, SESSIONS) for s in ("X", "Y")]
    every = {s.date for s in SESSIONS}
    unfiltered = run(settings, histories)
    assert run(settings, histories, entry_days={"X": every, "Y": every}) == unfiltered
    allowed = {"X": {s.date for s in SESSIONS[::2]}, "Y": set()}
    result = run(settings, histories, entry_days=allowed)
    assert result.trades and {t.symbol for t in result.trades} == {"X"}
    assert all(t.entered.date() in allowed["X"] for t in result.trades)
    slow = run(settings, histories, entry_days=allowed, skip_quiet_days=False)
    assert slow.trades == result.trades and slow.equity == result.equity


def test_benchmarks():
    a, b = (SymbolHistory(s, {}, {}, {SESSIONS[0].date: 10.0, SESSIONS[1].date: v})
            for s, v in (("A", 20.0), ("B", 10.0)))
    assert buy_and_hold([a, b], SESSIONS[:2], 200)[-1][1] == 300
    assert max_drawdown([100, 120, 90, 130]) == pytest.approx(0.25)


def test_periods_do_not_overlap():
    dates = [d for period in plan.PERIODS.values() for d in period]
    assert dates == sorted(dates) and len(set(dates)) == 6


@pytest.fixture
def saved_history(tmp_path, monkeypatch):
    """A complete miniature data folder for the whole report."""
    sessions = SESSIONS[:10]
    monkeypatch.setattr(plan, "PERIODS", dict.fromkeys(
        ("develop", "final"), (sessions[0].date, sessions[-1].date)))
    monkeypatch.setattr(plan, "GROUPS", {"watchlist": ("X", "SPY")})
    monkeypatch.setattr(plan, "RANDOM_POOL_PER_SYMBOL", 50)
    (tmp_path / "calendar.json").write_text(json.dumps(
        [[s.date.isoformat(), s.open.isoformat(), s.close.isoformat()] for s in ALL]))
    for symbol in ("X", "SPY"):
        h = wild_history(symbol, symbol, sessions)
        history._save(pd.DataFrame(
            [(b.start.isoformat(), b.open, b.high, b.low, b.close, b.volume)
             for rows in h.days.values() for b in rows],
            columns=["start", *history.PRICE_COLUMNS, "volume"]),
            history._path(tmp_path, symbol, 2026))
        closes = [float(rows[-1].close) for rows in h.days.values()]
        history._save(pd.DataFrame({"date": [d.isoformat() for d in h.days], "raw": closes,
                                    "split": closes, "total": closes}),
                      history._daily_path(tmp_path, symbol))
    return tmp_path


def test_full_report_and_one_time_final_exam(settings, saved_history, monkeypatch):
    text = report.run(settings, "final", "watchlist", saved_history, saved_history / "out")
    assert "Overall:" in text and "Strategy beats" in text and "(100.00%)" in text
    with pytest.raises(ConfigError, match="already taken"):
        report.run(settings, "final", "watchlist", saved_history, saved_history / "out")
    first = report.run(settings, "develop", "watchlist", saved_history, saved_history / "out")
    again = report.run(settings, "develop", "watchlist", saved_history, saved_history / "out")
    assert first == again
    monkeypatch.setattr(plan, "UPTREND_AVERAGE", 3)
    text = report.run(settings, "develop", "watchlist", saved_history, saved_history / "out",
                      uptrend=True)
    assert "Days in an uptrend: X" in text and "beats 98% of random" in text
    assert (saved_history / "out" / "develop-uptrend.txt").exists()
    # The unfiltered report is untouched.
    assert (saved_history / "out" / "develop-watchlist.txt").read_text() == first


def test_final_period_needs_confirmation(capsys):
    assert cli.main(["backtest", "run", "--period", "final"]) == 2
    assert "--final-exam" in capsys.readouterr().err
