"""Broker interface and the offline mock. The real adapter is alpaca_broker.py."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from .market_data import MarketData
from .models import ZERO, Bar, BrokerOrder, Fill, Order, OrderStatus, OrderType, Purpose, Side
from .scheduler import Clock

PRICE_STEP = Decimal("0.0001")


class BrokerError(RuntimeError):
    """The outcome is unknown (timeout, disconnect). Never blindly retry."""


class OrderRejected(RuntimeError):
    """The broker definitively refused the order."""


class Broker(Protocol):
    def submit_order(self, order: Order) -> BrokerOrder: ...
    def get_order(self, client_order_id: str) -> BrokerOrder | None: ...
    def list_open_orders(self) -> list[BrokerOrder]: ...
    def list_fills(self, client_order_id: str) -> list[Fill]: ...
    def get_positions(self) -> dict[str, Decimal]: ...
    def market_open(self) -> bool: ...

    def cancel_order(self, client_order_id: str) -> None:
        """Request cancellation. Only reconciliation shows whether it happened."""
        ...

    def entry_problem(self, symbol: str) -> str | None:
        """Why this symbol or account cannot be used for a purchase, if so."""
        ...


class MockBroker:
    """Deterministic simulated broker.

    An order placed at time T can only fill on bars that start at or after T.
    Fills use the bar's open plus adverse slippage; buys never exceed their
    limit. A stop triggers when the bar's low reaches it and fills at the stop,
    or at the open if the price jumped past it. Open sells reserve their shares.
    Real fills will differ. Test hooks: `next_submit`, `refuse`,
    `first_fill_fraction` and `connected`.
    """

    def __init__(self, data: MarketData, clock: Clock, slippage_bps: Decimal = ZERO) -> None:
        self._data = data
        self._clock = clock
        self._slippage = slippage_bps / 10_000
        self._orders: dict[str, BrokerOrder] = {}
        self._requests: dict[str, Order] = {}
        self._submitted_at: dict[str, datetime] = {}
        self._fills: list[Fill] = []
        self._advanced_to = clock.now()
        self.positions: dict[str, Decimal] = {}
        self.connected = True
        self.next_submit: Literal["ok", "reject", "timeout_accepted", "timeout_lost"] = "ok"
        self.refuse: set[Purpose] = set()
        self.first_fill_fraction = Decimal(1)

    def _check_connection(self) -> None:
        if not self.connected:
            raise BrokerError("simulated disconnect")

    def submit_order(self, order: Order) -> BrokerOrder:
        self._check_connection()
        behavior, self.next_submit = self.next_submit, "ok"
        if behavior == "reject" or order.purpose in self.refuse:
            raise OrderRejected("simulated rejection")
        if behavior == "timeout_lost":
            raise BrokerError("simulated timeout; order never arrived")
        if order.client_order_id in self._orders:
            raise OrderRejected("client_order_id must be unique")
        if order.side is Side.SELL:
            reserved = sum(
                (o.qty - o.filled_qty for o in self._orders.values()
                 if o.symbol == order.symbol and o.side is Side.SELL and not o.status.is_terminal),
                ZERO,
            )
            if order.qty > self.positions.get(order.symbol, ZERO) - reserved:
                raise OrderRejected("insufficient quantity available")
        accepted = BrokerOrder(
            order.client_order_id, f"mock-{order.client_order_id}", order.symbol,
            order.side, order.qty, OrderStatus.ACCEPTED, ZERO,
        )
        self._orders[order.client_order_id] = accepted
        self._requests[order.client_order_id] = order
        self._submitted_at[order.client_order_id] = self._clock.now()
        if behavior == "timeout_accepted":
            raise BrokerError("simulated timeout; order was accepted")
        return accepted

    def get_order(self, client_order_id: str) -> BrokerOrder | None:
        self._check_connection()
        return self._orders.get(client_order_id)

    def list_open_orders(self) -> list[BrokerOrder]:
        self._check_connection()
        return [o for o in self._orders.values() if not o.status.is_terminal]

    def list_fills(self, client_order_id: str) -> list[Fill]:
        self._check_connection()
        return [f for f in self._fills if f.client_order_id == client_order_id]

    def cancel_order(self, client_order_id: str) -> None:
        self._check_connection()
        order = self._orders[client_order_id]
        if not order.status.is_terminal:
            self._orders[client_order_id] = replace(order, status=OrderStatus.CANCELED)

    def get_positions(self) -> dict[str, Decimal]:
        self._check_connection()
        return dict(self.positions)

    def market_open(self) -> bool:
        return True

    def entry_problem(self, symbol: str) -> str | None:
        return None

    # --- simulation driver ---
    def advance(self, now: datetime) -> None:
        """Match working orders against bars completed since the last call."""
        for client_id in list(self._orders):
            request = self._requests[client_id]
            since = max(self._submitted_at[client_id], self._advanced_to)
            for bar in self._data.get_bars(request.symbol, now):
                if bar.start >= since and not self._orders[client_id].status.is_terminal:
                    self._match(client_id, request, bar)
        self._advanced_to = now

    def expire_day_orders(self) -> None:
        for client_id, order in self._orders.items():
            if not order.status.is_terminal:
                self._orders[client_id] = replace(order, status=OrderStatus.EXPIRED)

    def _match(self, client_id: str, request: Order, bar: Bar) -> None:
        sign = 1 if request.side is Side.BUY else -1
        base = bar.open
        if request.order_type is OrderType.STOP:
            assert request.stop_price is not None and request.side is Side.SELL
            if bar.low > request.stop_price:
                return
            base = min(bar.open, request.stop_price)
        price = (base * (1 + sign * self._slippage)).quantize(PRICE_STEP)
        if request.order_type is OrderType.LIMIT:
            assert request.limit_price is not None and request.side is Side.BUY
            if price > request.limit_price:
                if bar.low > request.limit_price:
                    return
                price = request.limit_price
        state = self._orders[client_id]
        qty = state.qty - state.filled_qty
        if state.filled_qty == 0 and self.first_fill_fraction < 1:
            qty = (qty * self.first_fill_fraction).quantize(Decimal("0.000001"))
        filled = state.filled_qty + qty
        self._fills.append(
            Fill(f"mockfill-{len(self._fills) + 1}-{client_id}", client_id, request.symbol,
                 request.side, qty, price, bar.start)
        )
        status = OrderStatus.FILLED if filled == state.qty else OrderStatus.PARTIALLY_FILLED
        self._orders[client_id] = replace(state, filled_qty=filled, status=status)
        held = self.positions.get(request.symbol, ZERO) + sign * qty
        self.positions[request.symbol] = held
        if held == 0:
            del self.positions[request.symbol]
