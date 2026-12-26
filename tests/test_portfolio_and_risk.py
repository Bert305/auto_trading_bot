from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest

from trading_bot.models import Fill, Side
from trading_bot.portfolio import Ledger, LedgerError
from trading_bot.risk import EntryContext, check_entry, check_exit, loss_threshold_hit
from trading_bot.scheduler import Phase, StaticNyseCalendar, settlement_date

AT = datetime(2026, 6, 16, 15, 0, tzinfo=UTC)
TODAY, TOMORROW = date(2026, 6, 16), date(2026, 6, 17)


def fill(n, side, qty, price):
    return Fill(f"f{n}", f"o{n}", "X", side, D(qty), D(price), AT)


@pytest.fixture
def ledger():
    return Ledger(D(200), lambda d: settlement_date(StaticNyseCalendar(), d, 1))


def test_fills_apply_once_and_sales_settle_next_session(ledger):
    assert ledger.apply_fill(fill(1, Side.BUY, "2", "20"))
    assert not ledger.apply_fill(fill(1, Side.BUY, "2", "20"))
    ledger.apply_fill(fill(2, Side.SELL, "1", "25"))
    assert ledger.cash == 185 and ledger.realized_by_date == {TODAY: D(5)}
    assert ledger.settled_cash(TODAY) == 160
    assert ledger.settled_cash(TOMORROW) == 185
    assert ledger.unrealized({"X": D(22)}) == 2
    assert ledger.equity({"X": D(22)}) == 207


def test_no_shorts_and_no_borrowing(ledger):
    with pytest.raises(LedgerError):
        ledger.apply_fill(fill(1, Side.SELL, "1", "10"))
    with pytest.raises(LedgerError):
        ledger.apply_fill(fill(2, Side.BUY, "3", "100"))


OK = EntryContext(
    phase=Phase.TRADING, price=D(100), kill_switch=False, loss_locked=False, data_problem=None,
    unpriced_positions=False, blocking_issues=(), unprotected_overnight=(),
    already_exposed=False, duplicate_signal=False, open_exposures=0, entries_today=0,
    settled_cash=D(200), reserved_cash=D(0),
)


def test_position_size_never_exceeds_the_cap(settings):
    decision = check_entry(OK, settings.risk)
    assert decision.approved
    assert D("49.99") < decision.qty * decision.limit_price <= 50


def test_reserve_and_working_orders_limit_the_budget(settings):
    decision = check_entry(replace(OK, settled_cash=D(120), reserved_cash=D(50)), settings.risk)
    assert decision.approved and D("19.99") < decision.qty * decision.limit_price <= 20
    assert not check_entry(replace(OK, settled_cash=D(50)), settings.risk).approved


@pytest.mark.parametrize(
    "change",
    [
        {"phase": Phase.EXIT_ONLY}, {"phase": Phase.RESEARCH}, {"kill_switch": True},
        {"loss_locked": True}, {"data_problem": "stale"}, {"unpriced_positions": True},
        {"blocking_issues": ("unknown order",)}, {"unprotected_overnight": ("Y",)},
        {"already_exposed": True}, {"duplicate_signal": True}, {"open_exposures": 3},
        {"entries_today": 3}, {"price": D(0)}, {"price": D("NaN")},
    ],
)
def test_each_rule_alone_blocks_an_entry(settings, change):
    decision = check_entry(replace(OK, **change), settings.risk)
    assert not decision.approved and decision.qty == 0


def test_loss_threshold_boundary(settings):
    assert not loss_threshold_hit(D("195.01"), D(200), settings.risk)
    assert loss_threshold_hit(D("195.00"), D(200), settings.risk)


def test_exit_gate():
    ok = dict(market_open=True, broker_connected=True, working_orders=False, sellable_qty=D(1))
    assert check_exit(**ok) == ()
    for change in ({"market_open": False}, {"broker_connected": False},
                   {"working_orders": True}, {"sellable_qty": D(0)}):
        assert check_exit(**{**ok, **change})
