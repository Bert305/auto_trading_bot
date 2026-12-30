"""Phase 6: what happens when things break, mostly while a position is open."""

import logging
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from conftest import DIP, FIVE
from test_alpaca import Rig, fast, loop, rig  # noqa: F401
from test_alpaca import SESSION

from trading_bot.models import OrderStatus, Purpose
from trading_bot.storage import StorageUnavailable

EARLY_CLOSE = date(2026, 11, 27)  # 1:00 PM


class Outage:
    """Every database call fails while `down` is set, as when the network drops."""

    def __init__(self, storage, monkeypatch):
        self.down = False
        run = storage._run

        def guarded(*args, **kwargs):
            if self.down:
                raise StorageUnavailable("simulated outage")
            return run(*args, **kwargs)

        monkeypatch.setattr(storage, "_run", guarded)


# --- database outages while holding a position ----------------------------------
def test_long_outage_keeps_the_stop_then_the_trailing_exit_still_works(harness, monkeypatch):
    h = harness({"DEMO1": [*DIP, "96", "104", "104", "104", "104", "104", "104", "100"]})
    h.run(7)
    outage = Outage(h.storage, monkeypatch)
    outage.down = True
    h.run(5)  # 25 minutes
    assert [o.side for o in h.broker.list_open_orders()] == ["SELL"]  # the stop is untouched
    outage.down = False
    h.run(2)
    assert len(h.orders(Purpose.EXIT)) == 1 and not h.broker.positions
    assert not h.engine.ledger.positions and "DATABASE_OUTAGE" in h.kinds()


def test_stop_that_fires_during_an_outage_is_recorded_once_and_not_sold_again(harness, monkeypatch):
    h = harness({"DEMO1": [*DIP, "96", "96", "90"]})
    h.run(7)
    outage = Outage(h.storage, monkeypatch)
    outage.down = True
    h.run(3)
    assert not h.broker.positions and h.engine.ledger.positions  # not known here yet
    outage.down = False
    h.run(2)
    assert not h.engine.ledger.positions and not h.orders(Purpose.EXIT)
    assert len(h.storage.fills()) == 2


def test_outage_across_the_end_of_day_sale_still_sells(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(73)
    outage = Outage(h.storage, monkeypatch)
    outage.down = True
    h.run(3)  # past 15:50, when the sale was due
    outage.down = False
    h.run(2)
    assert not h.broker.positions and "end of day" in h.orders(Purpose.EXIT)[0].reason


def test_waiting_purchase_is_cancelled_during_an_outage(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(5)
    outage = Outage(h.storage, monkeypatch)
    outage.down = True
    h.engine.tick()
    assert not h.broker.list_open_orders()  # it could have filled with no stop behind it
    h.run(1)
    outage.down = False
    h.run(1)
    assert h.orders()[0].status is OrderStatus.CANCELED and not h.broker.positions


def test_unprotected_position_is_named_during_an_outage(harness, monkeypatch, caplog):
    h = harness({"DEMO1": DIP})
    h.run(5)
    outage = Outage(h.storage, monkeypatch)
    h.clock.set(h.clock.now() + FIVE)
    h.broker.advance(h.clock.now())  # bought, but its stop was never placed
    outage.down = True
    with caplog.at_level(logging.ERROR):
        h.engine.tick()
    assert "NO STOP at the broker for DEMO1" in caplog.text
    outage.down = False
    h.engine.tick()
    assert h.engine.unprotected() == []


def test_total_network_loss_is_survived(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(6)
    outage = Outage(h.storage, monkeypatch)
    outage.down, h.broker.connected = True, False
    h.run(3)
    outage.down, h.broker.connected = False, True
    h.run(1)
    assert h.engine.unprotected() == [] and len(h.orders(Purpose.STOP)) == 1


def test_outage_is_logged_calmly(harness, monkeypatch, caplog):
    h = harness({"DEMO1": ["100"]})
    h.run(1)
    outage = Outage(h.storage, monkeypatch)
    outage.down = True
    with caplog.at_level(logging.INFO):
        for _ in range(132):  # 11 minutes of 5-second passes
            h.clock.set(h.clock.now() + timedelta(seconds=5))
            h.engine.tick()
    lines = [r for r in caplog.records if "DATABASE UNAVAILABLE" in r.message]
    assert len(lines) == 3  # at the start, then every five minutes


def test_connection_that_drops_again_while_recovering(harness, monkeypatch):
    h = harness({"DEMO1": DIP})
    h.run(6)
    outage = Outage(h.storage, monkeypatch)
    outage.down = True
    h.run(1)
    outage.down = False
    save, calls = h.storage.save_event, []

    def flaky(run_id, event):
        calls.append(event.kind)
        if event.kind == "DATABASE_OUTAGE" and calls.count("DATABASE_OUTAGE") == 1:
            raise StorageUnavailable("dropped again")
        save(run_id, event)

    monkeypatch.setattr(h.storage, "save_event", flaky)
    h.run(2)
    assert h.kinds().count("DATABASE_OUTAGE") == 1 and h.engine.unprotected() == []


@pytest.mark.parametrize("kind", ["KILL_SWITCH", "DAILY_LOSS_LOCK"])
def test_alert_that_could_not_be_saved_is_saved_later(harness, settings, monkeypatch, kind):
    h = harness({"DEMO1": [*DIP, "96", "80"]})
    h.run(6)
    if kind == "KILL_SWITCH":
        settings.storage.kill_switch_path.touch()
    save, failed = h.storage.save_event, []

    def flaky(run_id, event):
        if event.kind == kind and not failed:
            failed.append(kind)
            raise StorageUnavailable("dropped")
        save(run_id, event)

    monkeypatch.setattr(h.storage, "save_event", flaky)
    h.run(3)
    assert failed and h.kinds().count(kind) == 1


# --- runs that never closed ------------------------------------------------------
def test_unfinished_runs_are_closed_at_the_next_start(harness):
    h = harness({"DEMO1": DIP})
    other = h.open_storage("another-ledger")
    other.start_run("other-run", "paper", h.clock.now())
    h.run(1)
    h.restart()
    newest, crashed = h.storage.ledger_runs(5)
    assert (newest.status, crashed.status) == ("RUNNING", "INTERRUPTED")
    assert crashed.finished_at is None  # nobody knows when it really stopped
    assert other.ledger_runs(5)[0].status == "RUNNING"  # other ledgers are left alone


# --- the real-time loop ------------------------------------------------------------
def test_loop_survives_an_outage_at_the_close_and_still_reports(
    settings, tmp_path, capsys, monkeypatch
):
    r = Rig(fast(settings), tmp_path / "a.db", DIP)
    monkeypatch.setattr(r.engine, "startup", lambda: None)
    outage = Outage(r.storage, monkeypatch)

    def network(now):
        since_close = now - SESSION.close
        outage.down = timedelta(minutes=-5) < since_close < timedelta(minutes=10)

    with closing(r.storage):
        assert loop(r, network) == 0
        assert r.storage.ledger_runs(1)[0].status == "COMPLETED"
    assert "Session report" in capsys.readouterr().out


def test_loop_stops_by_itself_if_the_database_never_returns(
    settings, tmp_path, capsys, monkeypatch
):
    r = Rig(fast(settings), tmp_path / "a.db", DIP)
    monkeypatch.setattr(r.engine, "startup", lambda: None)
    outage = Outage(r.storage, monkeypatch)
    with closing(r.storage):
        with pytest.raises(StorageUnavailable):
            loop(r, lambda now: setattr(outage, "down", now > SESSION.open + timedelta(hours=1)))
    assert r.clock.now() <= r.engine.plan.shutdown + timedelta(minutes=1)
    assert "Last known open positions" in capsys.readouterr().err


def test_unexpected_error_is_recorded_and_positions_are_named(
    settings, tmp_path, capsys, monkeypatch
):
    r = Rig(fast(settings), tmp_path / "a.db", DIP)
    monkeypatch.setattr(r.engine, "startup", lambda: None)
    step = r.engine.step

    def bug():
        step()
        if r.engine.ledger.positions:
            raise ZeroDivisionError("a bug")

    monkeypatch.setattr(r.engine, "step", bug)
    with closing(r.storage):
        with pytest.raises(ZeroDivisionError):
            loop(r)
        assert r.storage.ledger_runs(1)[0].status == "FAILED"
        assert "SESSION_FAILED" in r.kinds()
        assert r.server.of("stop")[0]["status"] == "new"
    err = capsys.readouterr().err
    assert " X" in err and "Alpaca" in err


# --- the rest of the review list -------------------------------------------------------
def test_early_close_sells_before_one_o_clock(harness):
    h = harness({"DEMO1": ["100"] * 20 + DIP, "DEMO2": ["100"] * 36 + DIP}, day=EARLY_CLOSE)
    h.run(39)
    assert "DEMO1" in h.engine.ledger.positions
    h.run(1)  # 12:50
    assert "end of day" in h.orders(Purpose.EXIT)[0].reason
    h.run(2)
    assert h.clock.now() == h.session.close
    h.engine.shutdown("COMPLETED")
    assert not h.broker.positions
    assert [o.symbol for o in h.orders(Purpose.ENTRY)] == ["DEMO1"]  # DEMO2 came too late


def test_dead_price_feed_does_not_stop_the_end_of_day_sale(harness):
    h = harness({"DEMO1": DIP})
    h.run(6)
    frozen = h.data.get_bars("DEMO1", h.clock.now())
    get_bars = h.data.get_bars
    # The engine sees no new prices, while the broker still does.
    h.engine.data = type("Dead", (), {"get_bars": lambda self, s, now: (
        frozen if s == "DEMO1" else get_bars(s, now))})()
    h.run(72)
    assert "BAD_DATA" in h.kinds() and not h.broker.positions
    assert "end of day" in h.orders(Purpose.EXIT)[0].reason


def test_kill_switch_does_not_stop_the_end_of_day_sale(harness, settings):
    h = harness({"DEMO1": DIP})
    h.run(6)
    settings.storage.kill_switch_path.touch()
    h.run(1)
    h.restart()
    h.run(71)
    assert not h.broker.positions and len(h.orders(Purpose.ENTRY)) == 1


@pytest.mark.parametrize("how", ["stop", "sale"])
def test_partly_filled_sell_finishes_without_overselling(rig, how):  # noqa: F811
    r = rig([*DIP, "100", "96.5"])
    r.run(5)
    r.tick()
    r.run(1)
    bought = r.held()
    third = (bought / 3).quantize(D("0.000001"))
    if how == "stop":
        r.server.fill(r.server.of("stop")[0], third, D("94.08"))
        r.tick(2)
        assert r.engine.ledger.positions["X"].qty == bought - third
        assert r.engine.unprotected() == []  # the same stop covers the rest
        r.run(1)
        r.tick(3)
    else:
        fill = r.server.fill
        r.server.fill = lambda order, qty, price=None: fill(
            order, third if order is r.server.of("market")[0] else qty, price)
        r.run(1)
        r.tick(3)
        first = r.server.of("market")[0]
        assert first["status"] == "partially_filled" and len(r.server.of("market")) == 1
        first["status"] = "canceled"  # the broker gives up on the rest
        r.tick(3)
    assert r.held() == 0 and not r.engine.ledger.positions
    sold = sum(f.qty for f in r.storage.fills() if f.side == "SELL")
    assert sold == bought


def test_restart_between_cancelling_the_stop_and_selling(rig):  # noqa: F811
    r = rig([*DIP, "100", "96.5"])
    r.run(5)
    r.tick()
    r.run(1)
    r.server.slow_cancel = True
    r.run(1)  # wants to sell; the stop is still being cancelled
    r.server.settle_cancels()
    engine = type(r.engine)(r.settings, SESSION, r.clock, r.engine.calendar, r.data, r.broker,
                            r.storage, "alpaca-test", "after-crash")
    engine.startup()
    r.engine = engine
    r.tick(3)
    assert r.held() == 0 or r.engine.unprotected() == []
    assert len(r.server.of("market")) <= 1
