from datetime import date, timedelta

import pytest

from trading_bot.backtest.rotation import (
    DailyPrices,
    beats_random,
    choose,
    hold_all,
    month_ends,
    simulate,
)

DAYS = [d for i in range(200) if (d := date(2026, 1, 1) + timedelta(days=i)).weekday() < 5]


def prices(**paths):
    close = {s: [float(f(i)) for i in range(len(DAYS))] for s, f in paths.items()}
    opens = {s: [c[0], *c[:-1]] for s, c in close.items()}  # each opens at the prior close
    return DailyPrices(DAYS, opens, close)


def test_month_ends_leave_out_an_unfinished_month():
    ends = [DAYS[i] for i in month_ends(DAYS)]
    assert ends[:2] == [date(2026, 1, 30), date(2026, 2, 27)]
    assert ends[-1] == date(2026, 6, 30) and DAYS[-1] > date(2026, 7, 1)


def test_ranking_and_trend_filter():
    p = prices(FAST=lambda i: 100 + 2 * i, SLOW=lambda i: 100 + i, DOWN=lambda i: 300 - i)
    for chosen in choose(p, DAYS[0], 20, 20, 3).values():
        assert chosen == ["FAST", "SLOW"]  # DOWN is below its average
    assert set(map(tuple, choose(p, DAYS[0], 20, 20, 1).values())) == {("FAST",)}


def test_future_prices_never_change_past_picks():
    p = prices(A=lambda i: 100 + i, B=lambda i: 100 + (i % 7))
    q = prices(A=lambda i: 100 + i if i < 80 else 1, B=lambda i: 100 + (i % 7))
    before = {i: c for i, c in choose(p, DAYS[0], 20, 20, 1).items() if i < 80}
    assert before == {i: c for i, c in choose(q, DAYS[0], 20, 20, 1).items() if i < 80} != {}


def test_timing_costs_and_limits_by_hand(settings):
    p = prices(A=lambda i: 100, B=lambda i: 50, C=lambda i: 10, D=lambda i: 20)
    r = simulate(p, {5: ["A", "B", "C", "D"], 25: []}, settings.risk, 100, 0.02)
    assert r.dates[0] == DAYS[6] and r.equity[0] == 200  # nothing bought on the first day
    assert r.purchases == 3  # the reserve leaves no cash for D
    assert r.equity[1] == pytest.approx(200 - 150 * (1 - 1 / 1.01))
    assert r.sales == 3
    assert r.equity[-1] == pytest.approx(50 + 150 / 1.01 * 0.99 - 0.06)
    assert r.closed_returns[0] == pytest.approx(0.99 / 1.01 - 1 - 0.02 / 50)


def test_sale_money_is_reused_only_after_settling(settings):
    p = prices(A=lambda i: 100, B=lambda i: 100 if i < 27 else 200)
    r = simulate(p, {5: ["A"], 25: ["B"]}, settings.risk, 0, 0)
    # Signal on day 25, sale on 26, purchase at day 27's open (day 26's close).
    assert (r.purchases, r.sales, r.equity[-1]) == (2, 1, pytest.approx(250))


def test_benchmark_and_random_comparison(settings):
    p = prices(A=lambda i: 100 + i, B=lambda i: 100, C=lambda i: 100)
    held = hold_all(p, ["A"], 10, settings.risk, 3)
    assert held.equity[-1] == pytest.approx(50 + 150 * p.close["A"][-1] / p.open["A"][10])
    picks = {i: ["A"] for i in month_ends(DAYS)}
    assert beats_random(p, picks, settings.risk, 200) > 95
