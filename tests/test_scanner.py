"""The stock filter, on invented stocks. No network."""

import json
import random
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace as NS

import pytest

from trading_bot import scanner
from trading_bot.config import PROJECT_ROOT, ConfigError
from trading_bot.scanner import Stock, average_true_range, choose, correlation, is_leveraged
from trading_bot.scheduler import SimulatedClock, StaticNyseCalendar

CAL = StaticNyseCalendar()
SESSIONS = [s for i in range(40) if (s := CAL.session(date(2026, 6, 1) + timedelta(days=i)))][:21]
NOW = SESSIONS[-1].close + timedelta(hours=2)


@pytest.mark.parametrize("name, blocked", [
    ("ProShares UltraPro QQQ", True), ("ProShares UltraPro Short QQQ", True),
    ("Direxion Daily Semiconductor Bull 3X ETF", True), ("GraniteShares 2x Long NVDA Daily", True),
    ("T-Rex 1.5X Inverse", True), ("iPath S&P 500 VIX Short-Term Futures", True),
    ("NVIDIA Corporation Common Stock", False), ("SPDR S&P 500 ETF Trust", False),
    ("Webull Corporation", False), ("3M Company", False),
])
def test_leveraged_funds_are_recognized(name, blocked):
    assert is_leveraged(name) is blocked


def test_average_true_range_counts_overnight_gaps():
    # The second day only moves 1, but opens far below the first close.
    assert average_true_range([(101, 99, 100), (91, 90, 90)]) == pytest.approx(10 / 90)


def moves(seed, like=None, noise=0.0):
    rng = random.Random(seed)
    times = [SESSIONS[0].open + timedelta(minutes=30 * i) for i in range(200)]
    return {t: (like[t] if like else 0) + rng.gauss(0, noise if like else 1) for t in times}


def test_correlation():
    base = moves("a")
    assert correlation(base, moves("b", base, 0.1)) > 0.9
    assert abs(correlation(base, moves("c"))) < 0.3
    assert correlation(base, {}) == 1.0  # unknown counts as similar


def stock(symbol, dollars=1e9):
    return Stock(symbol, symbol, 50, dollars, 0.03, 1.0)


def test_similar_and_expensive_stocks_are_refused(monkeypatch):
    monkeypatch.setattr(scanner, "MAX_TOGETHER", 1)
    chips = moves("chips")
    found = {s: moves(s, chips, 0.1) for s in ("W", "A", "B")} | {s: moves(s) for s in "CDEF"}
    looked_up = []

    def spread(symbol):
        looked_up.append(symbol)
        return {"C": 9.0, "D": None}.get(symbol, 1.0)

    chosen, rejected = choose(
        [stock("W")], [stock(s, 1e9 - i) for i, s in enumerate("ABCDEF")], found, spread, target=3)
    # A joins W; B would be the third of a kind; C is expensive; D unknown; E fills the list.
    assert [s.symbol for s in chosen] == ["W", "A", "E"]
    assert [(s.symbol, s.reason) for s in rejected] == [
        ("B", "moves together with 2 on the list"), ("C", "spread 9.0 bps"), ("D", "no spread data")]
    assert [s.together_with for s in chosen] == [1, 1, 0]
    assert "B" not in looked_up and "F" not in looked_up  # no wasted requests


class FakeSource:
    """Each symbol breaks one rule, named by the symbol."""

    def assets(self):
        return {s: s for s in ("GOOD", "CHEAP", "QUIET", "CALM", "YOUNG", "GAPS")} | {
            "LEVER": "Daily 3X Bull"}

    def bars(self, symbols, minutes, start, live=False):
        assert symbols
        if start < SESSIONS[0].open - timedelta(days=300):
            # YOUNG took over an old ticker: trading, but only for the last 140 days.
            return {s: [NS()] * (140 if s == "YOUNG" else 251) for s in symbols}
        if minutes == 0:
            return {s: [self._day(s, x) for x in SESSIONS] for s in symbols}
        rng = {s: random.Random(s) for s in symbols}
        step = timedelta(minutes=minutes)
        return {s: [NS(timestamp=x.open + i * step, open=100.0, close=100 + rng[s].gauss(0, 1))
                    for x in SESSIONS if x.open >= start
                    for i in range((x.close - x.open) // step) if not (s == "GAPS" and i % 5 == 0)]
                for s in symbols}

    def _day(self, s, session):
        price, width = (5.0 if s == "CHEAP" else 50.0), (0.001 if s == "CALM" else 0.04)
        return NS(close=price, vwap=price, volume=1e6 if s == "QUIET" else 1e9,
                  high=price * (1 + width), low=price, timestamp=session.open)

    def spread(self, symbol, session):
        assert session == SESSIONS[-1]
        return 2.0


def test_every_rule_is_applied(settings):
    settings = replace(settings, paper=replace(settings.paper, watchlist=("OLD",)))
    result = scanner.scan(settings, FakeSource(), SESSIONS, NOW)
    assert [(s.symbol, s.status) for s in result.stocks] == [("OLD", "watching"), ("GOOD", "added")]
    assert {s.symbol: s.reason for s in result.rejected} == {
        "LEVER": "leveraged, inverse or volatility fund", "YOUNG": "less than a year old",
        "GAPS": "gaps in the live prices"}
    assert [n for _, n in result.funnel] == [7, 6, 5, 4, 3, 2, 1, 1]
    text = scanner.summary(result)
    assert "watchlist: [OLD, GOOD]" in text and "has not changed" in text


def test_it_saves_a_suggestion_and_waits_for_the_market_to_close(settings, tmp_path, monkeypatch):
    settings = replace(settings, paper=replace(settings.paper, watchlist=("OLD",)))
    monkeypatch.setattr(scanner, "AlpacaSource", lambda now: FakeSource())
    monkeypatch.setattr(scanner, "SystemClock", lambda: SimulatedClock(SESSIONS[-1].open))
    with pytest.raises(ConfigError, match="outside market hours"):
        scanner.run(settings, tmp_path)
    monkeypatch.setattr(scanner, "SystemClock", lambda: SimulatedClock(NOW))
    scanner.run(settings, tmp_path)
    saved = json.loads((tmp_path / f"{SESSIONS[-1].date}.json").read_text(encoding="utf-8"))
    assert saved["last_session"] == str(SESSIONS[-1].date) and len(saved["stocks"]) == 2


def test_trading_code_never_reads_the_scan():
    for name in ("engine", "paper", "risk", "strategy", "portfolio", "reconciliation", "config"):
        text = (PROJECT_ROOT / "src" / "trading_bot" / f"{name}.py").read_text(encoding="utf-8")
        assert "scanner" not in text
