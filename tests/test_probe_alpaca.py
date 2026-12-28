"""The probe's order handling, against a fake Alpaca client. Nothing is sent."""

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
from alpaca.common.exceptions import APIError

from trading_bot.config import PROJECT_ROOT

spec = importlib.util.spec_from_file_location("probe", PROJECT_ROOT / "scripts/probe_alpaca.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def error(status):
    return APIError('{"code": 1, "message": "no"}', NS(response=NS(status_code=status)))


class FakeAlpaca:
    """Reserves shares for open sells. Stops never trigger unless `trigger` is set."""

    def __init__(self, trigger=True, reserve=True):
        self.orders, self.position = {}, D(0)
        self.trigger, self.reserve = trigger, reserve

    def get_clock(self):
        now = datetime.now(UTC)
        return NS(is_open=True, timestamp=now, next_close=now + timedelta(hours=3))

    def get_stock_latest_trade(self, request):
        return {"X": NS(price=100.0, timestamp=datetime.now(UTC))}

    def get_open_position(self, symbol):
        if not self.position:
            raise error(404)
        return NS(qty=str(self.position))

    def get(self, path, query):
        return [{"order_id": str(o.id), "qty": o.filled_qty} for o in self.orders.values()]

    def submit_order(self, r):
        if any(o.client_order_id == r.client_order_id for o in self.orders.values()):
            raise error(422)
        qty, kind = D(str(r.qty)), r.type.value
        if r.side.value == "sell":
            open_qty = sum(D(o.qty) for o in self.orders.values() if o.status.value == "new")
            if r.time_in_force.value == "gtc" or (self.reserve and qty > self.position - open_qty):
                raise error(403)
        near = kind == "stop" and r.stop_price > 99 and self.trigger
        fills = kind in ("market", "limit") or near
        if fills:
            self.position += qty if r.side.value == "buy" else -qty
        order = NS(id=len(self.orders), client_order_id=r.client_order_id, qty=str(qty),
                   status=NS(value="filled" if fills else "new"), filled_qty=str(qty),
                   filled_avg_price="100", stop_price=str(getattr(r, "stop_price", "")),
                   expires_at=None, created_at=datetime.now(UTC))
        self.orders[order.id] = order
        return order

    def replace_order_by_id(self, order_id, r):
        old = self.orders[order_id]
        old.status = NS(value="replaced")
        new = NS(**{**vars(old), "id": len(self.orders), "status": NS(value="new"),
                    "client_order_id": r.client_order_id, "stop_price": str(r.stop_price)})
        self.orders[new.id] = new
        return new

    def cancel_order_by_id(self, order_id):
        self.orders[order_id].status = NS(value="canceled")

    def get_order_by_id(self, order_id):
        return self.orders[order_id]

    def get_order_by_client_id(self, client_id):
        for order in self.orders.values():
            if order.client_order_id == client_id:
                return order
        raise error(404)


@pytest.fixture
def run(monkeypatch):
    ticks = iter(range(10**9))
    monkeypatch.setattr(probe.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)

    def go(fake, expect=None):
        p = probe.Probe(fake, fake, "X")
        if expect:
            with pytest.raises(expect):
                p.run()
        else:
            p.run()
        assert fake.position == 0
        assert not [o for o in fake.orders.values() if o.status.value == "new"]
        return "\n".join(p.lines)

    return go


def test_full_run_ends_flat(run):
    text = run(FakeAlpaca())
    assert "REFUSED   market SELL" in text and "nothing is held" in text


def test_untriggered_stop_is_cancelled_and_position_sold(run):
    assert "INCONCLUSIVE" in run(FakeAlpaca(trigger=False))


def test_unreserved_shares_stop_the_run_without_overselling(run):
    run(FakeAlpaca(reserve=False), expect=probe.ProbeStopped)


def test_crash_after_a_lost_reply_is_cleaned_up(run):
    fake = FakeAlpaca()
    real = fake.submit_order

    def lose_reply(request):
        result = real(request)
        if request.type.value == "stop":
            fake.submit_order = real
            raise ConnectionError("lost reply")
        return result

    fake.submit_order = lose_reply
    run(fake, expect=ConnectionError)


@pytest.mark.parametrize(("method", "calls"), [("GET", 3), ("POST", 1), ("DELETE", 1)])
def test_only_reads_are_repeated_after_a_server_error(method, calls):
    replies = iter([500, 500, 200])
    seen = []

    def send(method, url, **options):
        seen.append(method)
        return NS(status_code=next(replies))

    probe.patient(send, wait=0)(method, "url")
    assert len(seen) == calls
