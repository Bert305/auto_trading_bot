from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from trading_bot.market_data import InMemoryMarketData, check_bars, make_bars

FIVE = timedelta(minutes=5)
START = datetime(2026, 6, 16, 14, 0, tzinfo=UTC)
BARS = make_bars("X", START, [D(100)] * 10, FIVE)
END = BARS[-1].end


def check(bars, now=END):
    return check_bars(bars, now, FIVE, timedelta(seconds=390), 20)


def test_good_data_passes_and_missing_data_fails():
    assert check(BARS).entry_problem is None
    assert check([]).exit_problem


def test_stale_and_incomplete_bars_are_unusable():
    assert check(BARS, END + timedelta(seconds=390)).exit_problem is None
    assert "stale" in check(BARS, END + timedelta(seconds=391)).exit_problem
    assert "incomplete" in check(BARS, END - timedelta(seconds=1)).exit_problem


def test_gap_blocks_entries_but_not_exits():
    result = check(BARS[:5] + BARS[6:])
    assert result.exit_problem is None and "missing bars" in result.entry_problem


def test_invalid_price_and_duplicate_bar():
    assert check([*BARS[:-1], replace(BARS[-1], low=D(0))]).exit_problem
    assert check([*BARS, BARS[-1]]).exit_problem


def test_source_never_reveals_an_unfinished_bar():
    source = InMemoryMarketData({"X": BARS})
    assert source.get_bars("X", END - timedelta(seconds=1)) == BARS[:-1]
