"""Shared value types. Everything that is money or quantity is a Decimal."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

ZERO = Decimal("0")


class Action(StrEnum):
    BUY_CANDIDATE = "BUY_CANDIDATE"
    HOLD = "HOLD"
    EXIT_CANDIDATE = "EXIT_CANDIDATE"


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"


class TimeInForce(StrEnum):
    DAY = "DAY"  # the only one Alpaca documents for fractional shares
    GTC = "GTC"


class Purpose(StrEnum):
    ENTRY = "ENTRY"
    STOP = "STOP"  # protective stop held by the broker
    EXIT = "EXIT"  # sale decided by this program


class OrderStatus(StrEnum):
    PENDING_SUBMIT = "PENDING_SUBMIT"  # saved locally, broker not yet confirmed
    UNKNOWN = "UNKNOWN"  # submission was ambiguous; must be reconciled
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    NOT_FOUND = "NOT_FOUND"  # broker confirmed it never received the order

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = {
    OrderStatus.FILLED,
    OrderStatus.CANCELED,
    OrderStatus.REJECTED,
    OrderStatus.EXPIRED,
    OrderStatus.NOT_FOUND,
}


@dataclass(frozen=True)
class Bar:
    symbol: str
    start: datetime
    interval: timedelta
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int

    @property
    def end(self) -> datetime:
        return self.start + self.interval


@dataclass(frozen=True)
class Signal:
    symbol: str
    action: Action
    reason: str
    price: Decimal
    bar_end: datetime


@dataclass(frozen=True)
class Order:
    client_order_id: str
    symbol: str
    side: Side
    order_type: OrderType
    qty: Decimal
    limit_price: Decimal | None
    session_date: date
    created_at: datetime
    reason: str
    purpose: Purpose
    stop_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    status: OrderStatus = OrderStatus.PENDING_SUBMIT
    broker_order_id: str | None = None
    filled_qty: Decimal = ZERO

    @property
    def remaining_qty(self) -> Decimal:
        return self.qty - self.filled_qty

    @property
    def is_ambiguous(self) -> bool:
        """Sent, or about to be, without a confirmed answer from the broker."""
        return self.status in (OrderStatus.PENDING_SUBMIT, OrderStatus.UNKNOWN)


@dataclass(frozen=True)
class BrokerOrder:
    """The broker's view of an order."""

    client_order_id: str
    broker_order_id: str
    symbol: str
    side: Side
    qty: Decimal
    status: OrderStatus
    filled_qty: Decimal


@dataclass(frozen=True)
class Fill:
    fill_id: str
    client_order_id: str
    symbol: str
    side: Side
    qty: Decimal
    price: Decimal
    filled_at: datetime
