"""The machine learning test, on invented prices."""

import random
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pandas as pd
import pytest
from test_backtest import SESSIONS, day_bars, wild_history

from trading_bot.backtest import learn, plan
from trading_bot.config import PROJECT_ROOT

pytest.importorskip("sklearn")
SMALL = plan.LEARN_SETTINGS | {"min_samples_leaf": 50}


def table(outcome, days=800):
    """One symbol, five rows a day; `outcome` turns a random feature into a result."""
    rng, rows = random.Random(1), []
    for n in range(days):
        day = date(2016, 1, 1) + timedelta(days=n)
        for slot in range(5):
            at = pd.Timestamp(day, tz="UTC") + pd.Timedelta(hours=14 + slot)
            values = [rng.gauss(0, 1) for _ in learn.FEATURES]
            net = outcome(values[0], rng)
            done = at + pd.Timedelta(minutes=30)
            rows.append(["X", day, at, *values, 100.0, net, done, 100.0, net - 0.002, done])
    columns = [f"{n}_{lv}" for lv in ("base", "harsh") for n in ("entry", "net", "exited")]
    return pd.DataFrame(rows, columns=["symbol", "day", "at", *learn.FEATURES, *columns])


def match(scored):
    return scored["guess"].rank().corr(scored["net_base"].rank())


def test_it_finds_a_real_pattern_but_not_one_in_noise():
    start = date(2017, 1, 1)
    real = learn.walk_forward(table(lambda x, r: 0.01 * x + r.gauss(0, 0.01)), start, SMALL)
    noise = learn.walk_forward(table(lambda x, r: r.gauss(0, 0.01)), start, SMALL)
    assert match(real) > 0.5
    assert abs(match(noise)) < 0.08
    assert real["day"].min() == start


def test_guesses_never_use_their_own_quarter_or_later():
    data = table(lambda x, r: 0.01 * x + r.gauss(0, 0.01))
    start, changed = date(2017, 1, 1), data.copy()
    later = changed["day"] >= start
    changed.loc[later, ["net_base", "net_harsh"]] = -9.0
    before = learn.walk_forward(data, start, SMALL)
    after = learn.walk_forward(changed, start, SMALL)
    first_quarter = before["day"] < date(2017, 4, 1)
    assert before.loc[first_quarter, "guess"].equals(after.loc[first_quarter, "guess"])
    assert not before.loc[~first_quarter, "guess"].equals(after.loc[~first_quarter, "guess"])


def test_features_ignore_the_future(settings, monkeypatch):
    monkeypatch.setattr(learn, "WARMUP_DAYS", 30)
    sessions = SESSIONS[:32]
    x, spy = (wild_history(s, s, sessions) for s in ("X", "SPY"))
    closes = [(s.date, float(x.days[s.date][-1].close)) for s in sessions]
    before = learn.examples(x, spy, closes, sessions, settings)
    day = sessions[30].date
    cut = x.days[day][5].end  # 10:00, the first half-hour mark
    for h in (x, spy):
        h.days[day] = [b if b.end <= cut else replace(b, open=D(5), high=D(6), low=D(4), close=D(5))
                       for b in h.days[day]]
        h.days[sessions[31].date] = day_bars(sessions[31], ["5"])
    closes[30:] = [(d, 5.0) for d, _ in closes[30:]]
    after = learn.examples(x, spy, closes, sessions, settings)
    assert before["at"].iloc[0] == cut
    assert before[learn.FEATURES].iloc[0].equals(after[learn.FEATURES].iloc[0])
    assert before["net_base"].iloc[0] != after["net_base"].iloc[0]  # the outcome does change
    assert len(before) == 2 * 12  # 10:00 to 15:30


def test_the_bots_limits_apply(settings):
    at = pd.Timestamp("2026-06-01 14:00", tz="UTC")
    def row(symbol, minutes, guess, lasts=30):
        start = at + pd.Timedelta(minutes=minutes)
        return {"symbol": symbol, "day": date(2026, 6, 1), "at": start, "guess": guess,
                "exited_base": start + pd.Timedelta(minutes=lasts) if lasts else pd.NaT}

    scored = pd.DataFrame([row("A", 0, 0.1, 90), row("B", 0, -0.1), row("A", 30, 0.9),
                           row("C", 30, 0.1, None), row("D", 60, 0.1), row("E", 60, 0.2),
                           row("F", 90, 0.5)])
    # A is held, C never fills but counts, E beats D for the third and last entry.
    assert learn.choose(scored, settings, "base")["symbol"].tolist() == ["A", "E"]


def test_trading_code_never_loads_the_model():
    for path in (PROJECT_ROOT / "src" / "trading_bot").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "sklearn" not in text
        assert path.name == "main.py" or not {"backtest", "shadow"} & set(text.split()), path
