"""Whole-engine behavior. DIP signals at bar 5 and fills during bar 6."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest
from conftest import DIP, FIVE

from trading_bot.models import OrderStatus, Side
from trading_bot.storage import StorageUnavailable

CRASH = [*DIP, "96", "80"]


def test_order_fills_on_the_bar_after_the_signal(harness):
    h = harness({"DEMO1": DIP})
    h.run(5)
    assert len(h.orders()) == 1 and not h.engine.ledger.positions
    signal_time = h.clock.now()
    h.run(1)
    assert h.storage.fills()[0].filled_at == signal_time
    assert h.orders()[0].status is OrderStatus.FILLED


def test_trailing_stop_exit(harness):
    h = harness({"DEMO1": [*DIP, "96", "104", "101", "100.88", "100.88"]})
    h.run(8)
    assert not h.orders(Side.SELL)
    h.run(2)
    assert "trailing stop" in h.orders(Side.SELL)[0].reason
    assert not h.engine.ledger.positions


def test_loss_lock_blocks_entries_allows_exit_and_survives_restart(harness):
    h = harness({"DEMO1": CRASH, "DEMO2": ["100"] * 6 + DIP})
    h.run(8)
    assert h.engine.daily.loss_locked
    assert h.orders(Side.SELL)[0].status is OrderStatus.FILLED
    baseline = h.engine.daily.baseline_equity
    h.restart()
    assert h.engine.daily.loss_locked and h.engine.daily.baseline_equity == baseline
    h.run(6)
    assert [o.symbol for o in h.orders(Side.BUY)] == ["DEMO1"]
    assert "ENTRY_REFUSED" in h.kinds()


def test_kill_switch_cancels_entries_but_keeps_exits(harness, settings):
    h = harness({"DEMO1": CRASH, "DEMO2": ["100", *DIP]})
    h.run(6)  # DEMO1 is filled, DEMO2 has a working entry
    h.broker.first_fill_fraction = D("0.5")
    settings.storage.kill_switch_path.touch()
    h.run(2)
    demo2 = next(o for o in h.orders(Side.BUY) if o.symbol == "DEMO2")
    assert demo2.status is OrderStatus.CANCELED and demo2.filled_qty == demo2.qty / 2
    assert [o.symbol for o in h.orders(Side.SELL)] == ["DEMO1"]
    assert h.engine.ledger.positions["DEMO2"].qty == demo2.filled_qty  # not liquidated


def test_three_entries_respect_reserve_and_daily_cap(harness, settings):
    cfg = replace(settings, watchlist=("A", "B", "C", "D"))
    h = harness({s: DIP for s in cfg.watchlist}, cfg)
    h.run(7)
    assert [o.symbol for o in h.orders()] == ["A", "B", "C"]
    assert h.engine.ledger.cash >= settings.risk.min_cash_reserve


def test_timeout_after_acceptance_is_reconciled_not_retried(harness):
    h = harness({"DEMO1": DIP})
    h.run(4)
    h.broker.next_submit = "timeout_accepted"
    h.run(1)
    assert h.orders()[0].status is OrderStatus.UNKNOWN
    h.restart()
    h.run(1)
    assert [o.status for o in h.orders()] == [OrderStatus.FILLED]
    assert h.engine.ledger.positions["DEMO1"].qty == h.orders()[0].qty


def test_lost_submission_blocks_then_resolves(harness):
    h = harness({"DEMO1": DIP, "DEMO2": DIP})
    h.run(4)
    h.broker.next_submit = "timeout_lost"
    h.run(1)
    assert len(h.orders()) == 1  # the ambiguous DEMO1 order blocks DEMO2
    h.run(1)
    assert h.orders()[0].status is OrderStatus.NOT_FOUND
    assert not h.engine.ledger.positions


def test_same_bar_is_never_ordered_twice(harness):
    h = harness({"DEMO1": DIP})
    h.run(5)
    h.engine.step()
    h.restart()
    h.engine.step()
    assert len(h.orders()) == 1
    # Even if the exposure check were bypassed, the bar's order ID is taken.
    order = h.orders()[0]
    signal = replace(_signal(h), reason="again")
    h.engine._submit(h.clock.now(), signal, Side.BUY, order.qty, order.limit_price)
    assert len(h.orders()) == 1 and "DUPLICATE_ORDER" in h.kinds()


def _signal(h):
    from trading_bot.strategy import evaluate

    return evaluate(h.data.get_bars("DEMO1", h.clock.now()), h.settings.strategy)


def test_rejected_order_leaves_no_position(harness):
    h = harness({"DEMO1": DIP})
    h.run(4)
    h.broker.next_submit = "reject"
    h.run(2)
    assert h.orders()[0].status is OrderStatus.REJECTED and not h.engine.ledger.positions


def test_partial_fill_then_restart_keeps_quantity_and_peak(harness):
    h = harness({"DEMO1": [*DIP, "96", "104", "102"]})
    h.broker.first_fill_fraction = D("0.5")
    h.run(6)
    assert h.orders()[0].status is OrderStatus.PARTIALLY_FILLED
    h.run(1)
    before = h.engine.ledger.positions["DEMO1"]
    h.data.bars["DEMO1"] = [b for b in h.data.bars["DEMO1"] if b.close != 104]
    h.restart()
    after = h.engine.ledger.positions["DEMO1"]
    assert (after.qty, after.cost, after.peak_price) == (before.qty, before.cost, D(104))


def test_stale_data_blocks_entries_and_flags_blind_exits(harness):
    h = harness({"DEMO1": [*DIP, "96"], "DEMO2": ["100"] * 4 + DIP})
    h.run(6)
    h.data.bars["DEMO1"] = h.data.get_bars("DEMO1", h.clock.now())  # feed stops
    h.run(6)
    assert "BAD_DATA" in h.kinds()
    assert [o.symbol for o in h.orders()] == ["DEMO1"]  # P&L unknown: no DEMO2


def test_disconnect_delays_exit_then_recovers(harness):
    h = harness({"DEMO1": CRASH})
    h.run(6)
    h.broker.connected = False
    h.run(1)
    assert "EXIT_DELAYED" in h.kinds() and not h.orders(Side.SELL)
    h.broker.connected = True
    h.run(2)
    assert not h.engine.ledger.positions


def test_position_mismatch_blocks_entries(harness):
    h = harness({"DEMO1": DIP})
    h.broker.positions["DEMO9"] = D(1)
    h.run(6)
    assert not h.orders() and "RECONCILIATION" in h.kinds()


def test_no_entries_in_the_last_15_minutes(harness):
    h = harness({"DEMO1": ["100"] * 71 + DIP})  # signal at 15:50
    h.run(78)
    assert not h.orders() and "ENTRY_REFUSED" in h.kinds()


def test_overnight_position_is_reported_and_blocks_next_day(harness):
    h = harness({"DEMO1": DIP})
    h.run(78)
    h.engine.shutdown("COMPLETED")
    assert "OPEN_UNPROTECTED" in h.kinds() and h.engine.ledger.positions
    close_equity = h.engine.daily.ending_equity
    h.storage.close()
    h.open_day(date(2026, 6, 17), {"DEMO1": ["96"], "DEMO2": DIP})
    assert h.engine.daily.baseline_equity == close_equity
    h.run(6)
    assert [o.symbol for o in h.orders()] == ["DEMO1"]
    assert "ENTRY_REFUSED" in h.kinds()


def test_sleep_gap_is_reported(harness):
    h = harness({"DEMO1": ["100"]})
    h.run(1)
    h.clock.set(h.clock.now() + 6 * FIVE)
    h.engine.step()
    assert "LOOP_GAP" in h.kinds()


# --- database failures ------------------------------------------------------
def fail_once(monkeypatch, storage, method, after=False):
    """Break one call: before it runs, or after it succeeded (a lost reply)."""
    original = getattr(storage, method)

    def broken(*args, **kwargs):
        monkeypatch.setattr(storage, method, original)
        if after:
            original(*args, **kwargs)
        raise StorageUnavailable("simulated outage")

    monkeypatch.setattr(storage, method, broken)


def test_order_that_cannot_be_recorded_is_never_sent(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(4)
    fail_once(monkeypatch, h.storage, "insert_order")
    h.run(3)
    assert not h.orders() and not h.broker.positions
    assert "DATABASE_OUTAGE" in h.kinds()


def test_failure_right_after_submission_does_not_duplicate(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(4)
    fail_once(monkeypatch, h.storage, "update_order")
    h.run(1)
    assert [o.status for o in h.orders()] == [OrderStatus.PENDING_SUBMIT]
    h.run(2)
    assert [o.status for o in h.orders()] == [OrderStatus.FILLED]
    assert h.engine.ledger.positions["DEMO1"].qty == h.broker.positions["DEMO1"]


def test_fill_and_order_status_are_saved_together(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(5)
    fail_once(monkeypatch, h.storage, "update_order")  # after save_fill, same transaction
    h.run(1)
    assert not h.storage.fills() and not h.engine.ledger.positions
    h.run(1)
    assert len(h.storage.fills()) == 1 and "DEMO1" in h.engine.ledger.positions


def test_commit_with_a_lost_reply_is_recovered(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(5)
    original = h.storage.transaction

    @contextmanager
    def commit_then_drop():
        monkeypatch.setattr(h.storage, "transaction", original)
        with original():
            yield
        raise StorageUnavailable("simulated lost reply")

    monkeypatch.setattr(h.storage, "transaction", commit_then_drop)
    h.run(1)
    assert len(h.storage.fills()) == 1 and not h.engine.ledger.positions
    h.run(1)
    assert h.engine.ledger.positions["DEMO1"].qty == h.broker.positions["DEMO1"]


def test_long_outage_stops_the_session(harness, monkeypatch):
    h = harness({"DEMO1": DIP})

    def down():
        raise StorageUnavailable("simulated outage")

    monkeypatch.setattr(h.storage, "ensure_connected", down)
    h.run(2)
    with pytest.raises(StorageUnavailable):
        h.run(1)
