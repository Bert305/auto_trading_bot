"""Read-only checks against the real Alpaca PAPER API. No orders are placed.

Skipped unless RUN_ALPACA_PAPER_TESTS=1. Uses the keys in .env.
"""

import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from dotenv import load_dotenv

from trading_bot.alpaca_broker import AlpacaCalendar, AlpacaMarketData, AlpacaPaperBroker, connect
from trading_bot.config import PROJECT_ROOT
from trading_bot.scheduler import StaticNyseCalendar

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_ALPACA_PAPER_TESTS") != "1", reason="RUN_ALPACA_PAPER_TESTS is not 1"
)
SYMBOL = "SPY"  # only read, never traded


@pytest.fixture(scope="module")
def clients():
    load_dotenv(PROJECT_ROOT / ".env")
    return connect()


def test_account_clock_and_orders(clients):
    broker = AlpacaPaperBroker(clients[0])
    assert abs(broker.server_time() - datetime.now(UTC)) < timedelta(seconds=10)
    assert isinstance(broker.market_open(), bool)
    assert isinstance(broker.list_open_orders(), list) and isinstance(broker.get_positions(), dict)
    assert broker.entry_problem(SYMBOL) is None
    assert broker.get_order("this-id-does-not-exist") is None


def test_fill_history_request_is_accepted(clients):
    query = {"after": "2026-01-01T00:00:00Z", "direction": "asc", "page_size": 100}
    assert isinstance(clients[0].get("/account/activities/FILL", query), list)


def test_calendar_matches_the_offline_copy(clients):
    real, offline = AlpacaCalendar(clients[0]), StaticNyseCalendar()
    day = date(2026, 1, 1)
    while day.year < 2028:
        assert real.session(day) == offline.session(day), day
        day += timedelta(days=1)


def test_bars_are_complete_regular_session_bars(clients):
    calendar = AlpacaCalendar(clients[0])
    session = calendar.session(date(2026, 12, 23))
    data = AlpacaMarketData(clients[1], calendar, timedelta(minutes=5), 21)
    bars = data.get_bars(SYMBOL, session.open + timedelta(minutes=30))
    today = [b for b in bars if b.start >= session.open]
    assert len(today) == 6 and len(bars) >= 27
    assert all(isinstance(b.close, Decimal) and b.low <= b.close <= b.high for b in bars)
