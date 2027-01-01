"""The real SDK adapter and paper loop, against an in-memory server."""

import uuid
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
from alpaca.trading.client import TradingClient
from conftest import DAY, DIP, FIVE
from alpaca.common.exceptions import APIError
from fake_alpaca import FakeAlpaca
from requests import RequestException

from trading_bot import alpaca_broker, paper
from trading_bot.alpaca_broker import AlpacaCalendar, AlpacaMarketData, AlpacaPaperBroker
from trading_bot.broker import BrokerError, OrderRejected
from trading_bot.config import ConfigError
from trading_bot.engine import TradingEngine
from trading_bot.market_data import InMemoryMarketData, make_bars
from trading_bot.models import Order, OrderStatus, OrderType, Purpose, Side
from trading_bot.scheduler import SimulatedClock, StaticNyseCalendar, adjacent_session
from trading_bot.storage import SQLiteStorage

CAL = StaticNyseCalendar()
SESSION = CAL.session(DAY)


class Rig:
    """An engine connected to the fake server; `bars` moves prices bar by bar."""

    def __init__(self, settings, path, closes):
        self.settings = replace(settings, watchlist=("X",))
        self.closes = [D(c) for c in closes] + [D(closes[-1])] * (78 - len(closes))
        previous = adjacent_session(CAL, DAY, -1)
        self.data = InMemoryMarketData({
            "X": make_bars("X", previous.close - 25 * FIVE, [D(100)] * 25, FIVE)
            + make_bars("X", SESSION.open, self.closes, FIVE)})
        self.clock = SimulatedClock(SESSION.open)
        self.server = FakeAlpaca(self.clock)
        self.broker = AlpacaPaperBroker(self.server.client)
        self.storage = SQLiteStorage(path, "alpaca-test")
        self.engine = TradingEngine(self.settings, SESSION, self.clock, CAL, self.data, self.broker,
                                    self.storage, "alpaca-test", uuid.uuid4().hex)
        self.engine.startup()
        self.bar = 0

    def run(self, bars):
        for _ in range(bars):
            self.bar += 1
            self.clock.set(SESSION.open + self.bar * FIVE)
            self.server.set_price(self.closes[self.bar - 1])
            self.engine.step()

    def tick(self, count=1):
        for _ in range(count):
            self.clock.set(self.clock.now() + timedelta(seconds=5))
            self.engine.tick()

    def held(self):
        return self.server.positions.get("X", D(0))

    def kinds(self):
        return [e.kind for e in self.storage.events(self.engine.run_id)]


@pytest.fixture
def rig(settings, tmp_path):
    made = []

    def build(closes=DIP):
        made.append(Rig(settings, tmp_path / "a.db", closes))
        return made[-1]

    yield build
    for r in made:
        r.storage.close()


def test_entry_then_stop_within_one_tick_with_exact_values(rig):
    r = rig()
    r.run(5)
    r.tick()
    buy, stop = r.server.sent
    assert (buy["type"], buy["time_in_force"], buy["limit_price"]) == ("limit", "day", 96.19)
    assert (stop["type"], stop["side"], stop["time_in_force"]) == ("stop", "sell", "day")
    assert stop["stop_price"] == 94.08 and D(str(stop["qty"])) == D(str(buy["qty"])) == r.held()
    assert r.engine.unprotected() == []


def test_trailing_exit_waits_for_the_stop_to_be_cancelled(rig):
    r = rig([*DIP, "100", "96.5"])
    r.run(5)
    r.tick()
    r.run(1)
    r.server.slow_cancel = True
    r.run(1)
    r.tick(3)
    assert not r.server.of("market")  # still only the stop
    r.server.settle_cancels()
    r.tick(3)
    assert len(r.server.of("market")) == 1 and r.held() == 0
    assert not r.engine.ledger.positions


def test_stop_that_fills_while_being_cancelled_causes_no_second_sale(rig):
    r = rig([*DIP, "100", "96.5"])
    r.run(5)
    r.tick()
    r.run(1)
    r.server.slow_cancel = True
    r.run(1)
    r.server.set_price("90")  # hits the stop first
    r.tick(3)
    assert not r.server.of("market") and r.held() == 0 and not r.engine.ledger.positions


def test_partial_entry_is_cut_short_and_protected(rig):
    r = rig()
    r.server.fill_fraction = D("0.4")
    r.run(5)
    r.tick(2)
    assert r.server.of("limit")[0]["status"] == "canceled"
    assert D(r.server.of("stop")[0]["qty"]) == r.held() > 0
    assert r.engine.unprotected() == []


def test_stop_rejected_after_acceptance_sells_immediately(rig):
    r = rig()
    r.server.reject_stops_later = True
    r.run(5)
    r.tick(3)
    assert r.held() == 0 and len(r.server.of("market")) == 1 and not r.engine.ledger.positions


@pytest.mark.parametrize("failure", ["timeout", 504])
def test_lost_reply_never_duplicates_an_order(rig, failure):
    r = rig()
    r.run(4)
    r.server.lose_next_reply = failure
    r.run(1)
    assert r.storage.orders()[0].status is OrderStatus.UNKNOWN
    r.server.lose_next_reply = failure  # the stop's reply is lost too
    r.tick(3)
    assert [b["type"] for b in r.server.sent] == ["limit", "stop"]
    assert r.engine.unprotected() == [] and r.engine.ledger.positions["X"].qty == r.held()


@pytest.mark.parametrize("change", [{"fractionable": False}, {"tradable": False},
                                    {"status": "inactive"}])
def test_unusable_assets_are_not_bought(rig, change):
    r = rig()
    r.server.asset.update(change)
    r.run(5)
    assert not r.server.sent and "ENTRY_REFUSED" in r.kinds()


def test_unexpected_closure_sends_nothing(rig):
    r = rig()
    r.server.open = False
    r.run(5)
    assert not r.server.sent and "MARKET_CLOSED" in r.kinds()


# --- adapter details ----------------------------------------------------------
def order(**changes):
    base = Order("c1", "X", Side.BUY, OrderType.LIMIT, D("0.5"), D("10.01"), DAY,
                 SESSION.open, "", Purpose.ENTRY)
    return replace(base, **changes)


@pytest.fixture
def server():
    return FakeAlpaca(SimulatedClock(SESSION.open))


def test_reused_id_returns_the_existing_order(server):
    broker = AlpacaPaperBroker(server.client)
    first = broker.submit_order(order())
    assert broker.submit_order(order()).broker_order_id == first.broker_order_id
    assert len(server.orders) == 1


def test_refusals_and_inexact_values(server):
    broker = AlpacaPaperBroker(server.client)
    with pytest.raises(OrderRejected, match="insufficient"):
        broker.submit_order(order(side=Side.SELL, purpose=Purpose.EXIT))
    with pytest.raises(OrderRejected, match="exactly"):
        broker.submit_order(order(qty=D("0.1234567890123456789")))


def test_stop_limit_orders_send_both_prices(server):
    server.positions["X"] = D(1)
    AlpacaPaperBroker(server.client).submit_order(order(
        side=Side.SELL, purpose=Purpose.STOP, order_type=OrderType.STOP_LIMIT,
        stop_price=D("9.50"), limit_price=D("9.45")))
    assert (server.sent[0]["type"], server.sent[0]["stop_price"], server.sent[0]["limit_price"]) \
        == ("stop_limit", 9.5, 9.45)


def test_fills_are_paged_and_filtered_by_order(server, monkeypatch):
    monkeypatch.setattr(alpaca_broker, "ACTIVITY_PAGE", 2)
    broker = AlpacaPaperBroker(server.client)
    server.fill_fraction = D("0.2")
    broker.submit_order(order())
    broker.submit_order(order(client_order_id="c2"))
    first = next(iter(server.orders.values()))
    server.fill(first, D("0.1"))
    server.fill(first, D("0.3"))
    fills = broker.list_fills("c1")
    assert [f.qty for f in fills] == [D("0.1"), D("0.1"), D("0.3")]
    assert len({f.fill_id for f in fills}) == 3


def test_unknown_status_is_not_guessed(server):
    broker = AlpacaPaperBroker(server.client)
    broker.submit_order(order())
    next(iter(server.orders.values()))["status"] = "brand_new_state"
    with pytest.raises(BrokerError, match="unrecognized"):
        broker.get_order("c1")


def test_live_endpoint_is_refused_and_paper_never_resends(monkeypatch):
    with pytest.raises(ConfigError):
        AlpacaPaperBroker(TradingClient("k", "s", paper=False, raw_data=True))
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    trading, _ = alpaca_broker.connect()
    AlpacaPaperBroker(trading)
    assert trading._retry == 0


def test_calendar_and_bar_filtering():
    rows = [{"date": "2026-11-25", "open": "09:30", "close": "16:00"},
            {"date": "2026-11-27", "open": "09:30", "close": "13:00"}]
    calendar = AlpacaCalendar(NS(get_calendar=lambda request: rows))
    assert calendar.session(date(2026, 11, 26)) is None
    assert calendar.session(date(2026, 11, 27)) == CAL.session(date(2026, 11, 27))

    day = calendar.session(date(2026, 11, 27))
    times = [day.open - FIVE, day.open, day.open + FIVE, day.close]
    raw = [NS(timestamp=t, open=1.1, high=1.3, low=1.0, close=1.2, volume=5.0) for t in times]
    client = NS(get_stock_bars=lambda request: NS(data={"X": raw}))
    data = AlpacaMarketData(client, calendar, FIVE, 21)
    bars = data.get_bars("X", day.open + timedelta(minutes=9))
    assert [b.start for b in bars] == [day.open]  # no pre-market, no unfinished bar
    assert bars[0].close == D("1.2")


def bars_client(fail=lambda symbols: None):
    """Counts requests. `fail` may return an error to raise for some symbols."""
    asked = []

    def get(request):
        symbols = request.symbol_or_symbols
        symbols = [symbols] if isinstance(symbols, str) else list(symbols)
        asked.append(symbols)
        if error := fail(symbols):
            raise error
        bar = NS(timestamp=SESSION.open, open=1.1, high=1.3, low=1.0, close=1.2, volume=5.0)
        return NS(data={s: [bar] for s in symbols if s != "EMPTY"})

    return NS(get_stock_bars=get), asked


def test_watched_symbols_are_fetched_together_once_per_moment():
    client, asked = bars_client()
    data = AlpacaMarketData(client, CAL, FIVE, 21, ("X", "Y", "EMPTY"))
    now = SESSION.open + FIVE
    assert [len(data.get_bars(s, now)) for s in ("X", "Y", "EMPTY")] == [1, 1, 0]
    assert asked == [["X", "Y", "EMPTY"]]
    assert data.get_bars("X", now + FIVE) and len(asked) == 2  # never an old answer
    assert data.get_bars("HELD", now) and asked[-1] == ["HELD"]  # no longer on the list


@pytest.mark.parametrize("status, kept, requests", [(400, 1, 3), (429, 0, 1)])
def test_one_bad_symbol_does_not_hide_the_others(status, kept, requests):
    error = APIError("{}", NS(response=NS(status_code=status), request=None))
    client, asked = bars_client(lambda symbols: error if "BAD" in symbols else None)
    data = AlpacaMarketData(client, CAL, FIVE, 21, ("X", "BAD"))
    now = SESSION.open + FIVE
    assert [len(data.get_bars(s, now)) for s in ("X", "BAD")] == [kept, 0]
    assert len(asked) == requests


def test_a_dead_connection_is_not_retried_for_every_symbol():
    client, asked = bars_client(lambda symbols: RequestException())
    data = AlpacaMarketData(client, CAL, FIVE, 21, tuple("ABCDEFGH"))
    assert not any(data.get_bars(s, SESSION.open + FIVE) for s in "ABCDEFGH")
    assert len(asked) == 1


# --- the real-time loop -------------------------------------------------------
def loop(rig, on_time=lambda now: None):
    """Run a whole day instantly: sleeping just moves the clock."""
    def sleep(seconds):
        before = rig.clock.now()
        rig.clock.set(before + timedelta(seconds=seconds))
        index = int((rig.clock.now() - SESSION.open) / FIVE)
        if 0 <= index < 78:
            rig.server.set_price(rig.closes[index])
        if before < SESSION.close <= rig.clock.now():
            rig.server.expire_day_orders()
        on_time(rig.clock.now())

    return paper.run_loop(rig.engine, rig.clock, sleep)


def fast(settings):
    return replace(settings, paper=replace(settings.paper, poll_seconds=30))


def test_full_day_sells_before_the_close(settings, tmp_path, capsys, monkeypatch):
    r = Rig(fast(settings), tmp_path / "a.db", DIP)
    monkeypatch.setattr(r.engine, "startup", lambda: None)  # the rig already did it
    with closing(r.storage):
        assert loop(r) == 0
        assert [b["type"] for b in r.server.sent] == ["limit", "stop", "market"]
        assert r.held() == 0 and not r.engine.ledger.positions
        sold = datetime.fromisoformat(r.server.of("market")[0]["created_at"])
        assert SESSION.close - timedelta(minutes=10) <= sold < SESSION.close - timedelta(minutes=8)
        assert "LOOP_GAP" not in r.kinds()


def test_ctrl_c_after_a_buy_waits_for_its_stop(settings, tmp_path, capsys, monkeypatch):
    r = Rig(fast(settings), tmp_path / "a.db", DIP)
    monkeypatch.setattr(r.engine, "startup", lambda: None)

    def interrupt(now):
        if r.server.sent and not r.server.of("stop") and not getattr(r, "done", False):
            r.done = True
            raise KeyboardInterrupt

    with closing(r.storage):
        assert loop(r, interrupt) == 130
        assert r.server.of("stop")[0]["status"] == "new" and r.held() > 0
        assert "broker-held stop" in capsys.readouterr().out
