"""Alpaca PAPER trading and market data, through the official alpaca-py SDK.

The endpoint is fixed in code and checked again at connection time; there is no
setting that leads to live trading. Responses are read as raw JSON because the
API sends prices and quantities as text, which converts to Decimal exactly.
"""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus
from alpaca.trading.enums import TimeInForce as AlpacaTif
from alpaca.trading.requests import (
    GetCalendarRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    StopLimitOrderRequest,
    StopOrderRequest,
)
from requests import RequestException

from .broker import BrokerError, OrderRejected
from .config import ConfigError, assert_paper_endpoint
from .models import ZERO, Bar, BrokerOrder, Fill, Order, OrderStatus, OrderType, Side
from .scheduler import ET, Calendar, CalendarError, Session, adjacent_session

log = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 15
ACTIVITY_PAGE = 100

_FINAL = {
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELED,
    "replaced": OrderStatus.CANCELED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}
_WORKING = {
    "new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding", "held",
    "pending_cancel", "pending_replace", "pending_review", "stopped", "suspended", "calculated",
    "done_for_day",
}


def connect() -> tuple[TradingClient, StockHistoricalDataClient]:
    """Create paper clients from ALPACA_API_KEY and ALPACA_SECRET_KEY."""
    key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    if not key or not secret:
        raise ConfigError("ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env (paper keys)")
    trading = TradingClient(key, secret, paper=True, raw_data=True)
    data = StockHistoricalDataClient(key, secret)
    for client in (trading, data):
        client._session.request = functools.partial(
            client._session.request, timeout=HTTP_TIMEOUT_SECONDS
        )
    # The SDK resends requests by itself after a 504 timeout, orders included.
    trading._retry = 0
    return trading, data


def _call(action: Callable[[], Any]) -> Any:
    """Any failure becomes BrokerError: the outcome is unknown."""
    try:
        return action()
    except APIError as exc:
        raise BrokerError(f"HTTP {exc.status_code}: {exc}") from exc
    except (RequestException, ValueError) as exc:
        raise BrokerError(type(exc).__name__) from exc


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def exact_float(value: Decimal) -> float:
    """The SDK only takes floats. Refuse any value that would change on the way."""
    number = float(value)
    if Decimal(repr(number)) != value:
        raise OrderRejected(f"{value} cannot be sent exactly")
    return number


class AlpacaPaperBroker:
    def __init__(self, client: TradingClient) -> None:
        assert_paper_endpoint(str(getattr(client._base_url, "value", client._base_url)))
        self._client = client

    # --- orders ---
    def submit_order(self, order: Order) -> BrokerOrder:
        fields: dict[str, Any] = {
            "symbol": order.symbol,
            "qty": exact_float(order.qty),
            "side": OrderSide(order.side.value.lower()),
            "time_in_force": AlpacaTif(order.time_in_force.value.lower()),
            "client_order_id": order.client_order_id,
        }
        if order.limit_price is not None:
            fields["limit_price"] = exact_float(order.limit_price)
        if order.stop_price is not None:
            fields["stop_price"] = exact_float(order.stop_price)
        kind = {
            OrderType.MARKET: MarketOrderRequest,
            OrderType.LIMIT: LimitOrderRequest,
            OrderType.STOP: StopOrderRequest,
            OrderType.STOP_LIMIT: StopLimitOrderRequest,
        }[order.order_type]
        try:
            return _order(self._client.submit_order(kind(**fields)))
        except APIError as exc:
            if exc.status_code not in (400, 403, 404, 422):
                raise BrokerError(f"HTTP {exc.status_code}: {exc}") from exc
            # A refusal can also mean "this ID already exists", so look first.
            if existing := self.get_order(order.client_order_id):
                return existing
            raise OrderRejected(f"HTTP {exc.status_code}: {exc}") from exc
        except (RequestException, ValueError) as exc:
            raise BrokerError(type(exc).__name__) from exc

    def get_order(self, client_order_id: str) -> BrokerOrder | None:
        try:
            return _order(self._client.get_order_by_client_id(client_order_id))
        except APIError as exc:
            if exc.status_code == 404:
                return None
            raise BrokerError(f"HTTP {exc.status_code}: {exc}") from exc
        except (RequestException, ValueError) as exc:
            raise BrokerError(type(exc).__name__) from exc

    def list_open_orders(self) -> list[BrokerOrder]:
        request = GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)
        rows = _call(lambda: self._client.get_orders(request))
        # Orders placed by hand may have no share quantity; they are not ours.
        return [_order(row) for row in rows if row.get("qty")]

    def list_fills(self, client_order_id: str) -> list[Fill]:
        """Individual executions, from the account activity log."""
        raw = _call(lambda: self._client.get_order_by_client_id(client_order_id))
        fills, token = [], None
        while True:
            query = {"after": raw["created_at"], "direction": "asc", "page_size": ACTIVITY_PAGE}
            if token:
                query["page_token"] = token
            page = _call(lambda q=query: self._client.get("/account/activities/FILL", q)) or []
            for row in page:
                if row["order_id"] == raw["id"]:
                    fills.append(
                        Fill(row["id"], client_order_id, row["symbol"], Side(raw["side"].upper()),
                             Decimal(row["qty"]), Decimal(row["price"]),
                             _time(row["transaction_time"]))
                    )
            if len(page) < ACTIVITY_PAGE:
                return fills
            token = page[-1]["id"]

    def cancel_order(self, client_order_id: str) -> None:
        raw = _call(lambda: self._client.get_order_by_client_id(client_order_id))
        try:
            self._client.cancel_order_by_id(raw["id"])
        except APIError as exc:
            if exc.status_code not in (404, 422):  # already finished: reconciliation shows how
                raise BrokerError(f"HTTP {exc.status_code}: {exc}") from exc
        except (RequestException, ValueError) as exc:
            raise BrokerError(type(exc).__name__) from exc

    # --- account ---
    def get_positions(self) -> dict[str, Decimal]:
        rows = _call(self._client.get_all_positions)
        return {row["symbol"]: Decimal(row["qty"]) for row in rows}

    def server_time(self) -> datetime:
        return _time(_call(self._client.get_clock)["timestamp"])

    def market_open(self) -> bool:
        return bool(_call(self._client.get_clock)["is_open"])

    def entry_problem(self, symbol: str) -> str | None:
        account = _call(self._client.get_account)
        blocked = ("trading_blocked", "account_blocked", "trade_suspended_by_user")
        if account["status"] != "ACTIVE" or any(account.get(k) for k in blocked):
            return "the Alpaca account cannot trade right now"
        asset = _call(lambda: self._client.get_asset(symbol))
        if asset["status"] != "active" or not asset["tradable"]:
            return f"{symbol} is not tradable at Alpaca"
        if not asset["fractionable"]:
            return f"{symbol} does not support fractional shares"
        return None


def _order(raw: dict[str, Any]) -> BrokerOrder:
    state = raw["status"]
    filled = Decimal(raw["filled_qty"] or ZERO)
    if state in _FINAL:
        status = _FINAL[state]
    elif state in _WORKING:
        status = OrderStatus.PARTIALLY_FILLED if filled else OrderStatus.ACCEPTED
    else:
        raise BrokerError(f"unrecognized order status {state!r}")
    return BrokerOrder(
        raw["client_order_id"], raw["id"], raw["symbol"], Side(raw["side"].upper()),
        Decimal(raw["qty"]), status, filled,
    )


class AlpacaCalendar:
    """Exchange sessions from Alpaca, loaded one year at a time."""

    def __init__(self, client: TradingClient) -> None:
        self._client = client
        self._years: dict[int, dict[date, Session]] = {}

    def session(self, day: date) -> Session | None:
        if day.year not in self._years:
            request = GetCalendarRequest(start=date(day.year, 1, 1), end=date(day.year, 12, 31))
            rows = _call(lambda: self._client.get_calendar(request))
            if not rows:
                raise CalendarError(f"Alpaca has no calendar for {day.year}")
            self._years[day.year] = {s.date: s for s in map(self._parse, rows)}
        return self._years[day.year].get(day)

    @staticmethod
    def _parse(row: dict[str, Any]) -> Session:
        def at(clock: str) -> datetime:
            return datetime.fromisoformat(f"{row['date']}T{clock}").replace(tzinfo=ET)

        return Session(
            date.fromisoformat(row["date"]),
            at(row["open"]).astimezone(UTC),
            at(row["close"]).astimezone(UTC),
        )


class AlpacaMarketData:
    """Regular-session bars from the free IEX feed.

    IEX is one exchange, so its prices can differ from the wider market and
    quiet symbols have missing bars. Validation then blocks entries.

    The watched `symbols` are fetched together, once for each moment asked about.
    """

    def __init__(
        self, client: StockHistoricalDataClient, calendar: Calendar, interval: timedelta,
        warmup_bars: int, symbols: Sequence[str] = (),
    ) -> None:
        self._client = client
        self._calendar = calendar
        self._interval = interval
        self._warmup = warmup_bars
        self._symbols = tuple(symbols)
        # The moment asked about, and its prices; None means "ask one by one".
        self._together: tuple[datetime, dict[str, list[Any]] | None] | None = None

    def get_bars(self, symbol: str, now: datetime) -> list[Bar]:
        today = now.astimezone(ET).date()
        first, bars_available = today, 0
        while bars_available < self._warmup:
            session = adjacent_session(self._calendar, first, -1)
            first = session.date
            bars_available += int((session.close - session.open) / self._interval)
        rows = self._rows(symbol, session.open, now)
        bars = []
        for row in rows:
            start = row.timestamp.astimezone(UTC)
            hours = self._calendar.session(start.astimezone(ET).date())
            regular = hours and hours.open <= start and start + self._interval <= hours.close
            if regular and start + self._interval <= now:
                bars.append(
                    Bar(symbol, start, self._interval, *(
                        Decimal(str(p)) for p in (row.open, row.high, row.low, row.close)
                    ), int(row.volume))
                )
        return bars

    def _rows(self, symbol: str, start: datetime, now: datetime) -> list[Any]:
        if symbol in self._symbols:
            if self._together is None or self._together[0] != now:
                try:
                    self._together = now, self._fetch(list(self._symbols), start, now)
                except APIError as exc:
                    # One bad symbol must not hide the others, so ask for each by itself,
                    # unless Alpaca said there were too many requests already.
                    log.warning("no bars for the whole list: HTTP %s", exc.status_code)
                    self._together = now, {} if exc.status_code == 429 else None
                except (RequestException, ValueError, AttributeError) as exc:
                    log.warning("no bars for any symbol: %s", type(exc).__name__)
                    self._together = now, {}  # asking again one by one would only stall the bot
            if (found := self._together[1]) is not None:
                return found.get(symbol, [])
        try:
            return self._fetch(symbol, start, now).get(symbol, [])
        except (APIError, RequestException, ValueError, AttributeError) as exc:
            log.warning("no bars for %s: %s", symbol, type(exc).__name__)
            return []  # validation reports missing data and blocks entries

    def _fetch(self, symbols: str | list[str], start: datetime, now: datetime) -> dict[str, Any]:
        return self._client.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=TimeFrame(int(self._interval.total_seconds() // 60), TimeFrameUnit.Minute),
            start=start, end=now, feed=DataFeed.IEX, adjustment=Adjustment.SPLIT,
        )).data
