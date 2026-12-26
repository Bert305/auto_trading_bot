"""Bring local records in line with the broker, which is the source of truth.

This is also the only path by which fills enter the ledger, so a normal update
and recovery after a crash run exactly the same code. It never submits orders.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal

from .broker import Broker, BrokerError
from .models import ZERO, Fill, OrderStatus
from .portfolio import Ledger
from .storage import Storage

# A timed-out order may still be in flight. Wait before believing "not found".
NOT_FOUND_GRACE = timedelta(seconds=60)


@dataclass
class ReconcileResult:
    connected: bool = True
    issues: list[str] = field(default_factory=list)  # any issue blocks new entries
    new_fills: list[Fill] = field(default_factory=list)
    broker_positions: dict[str, Decimal] = field(default_factory=dict)


def reconcile(
    broker: Broker, storage: Storage, ledger: Ledger, order_prefix: str, now: datetime
) -> ReconcileResult:
    result = ReconcileResult()
    try:
        _sync_orders(broker, storage, ledger, now, result)
        for order in broker.list_open_orders():
            ours = order.client_order_id.startswith(order_prefix)
            if ours and storage.get_order(order.client_order_id) is None:
                result.issues.append(f"broker has an unrecorded order {order.client_order_id}")
        result.broker_positions = broker.get_positions()
    except BrokerError as exc:
        result.connected = False
        result.issues.append(f"broker unavailable: {exc}")
        return result

    for symbol, position in ledger.positions.items():
        held = result.broker_positions.get(symbol, ZERO)
        if held != position.qty:
            result.issues.append(f"{symbol}: ledger holds {position.qty}, broker holds {held}")
    for symbol in result.broker_positions.keys() - ledger.positions.keys():
        result.issues.append(f"{symbol}: broker holds a position the ledger does not know")
    return result


def _sync_orders(
    broker: Broker, storage: Storage, ledger: Ledger, now: datetime, result: ReconcileResult
) -> None:
    for order in storage.orders():
        if order.status.is_terminal:
            continue
        remote = broker.get_order(order.client_order_id)
        if remote is None:
            never_confirmed = order.status in (OrderStatus.PENDING_SUBMIT, OrderStatus.UNKNOWN)
            if never_confirmed and now - order.created_at >= NOT_FOUND_GRACE:
                storage.update_order(replace(order, status=OrderStatus.NOT_FOUND), now)
            else:
                result.issues.append(f"order {order.client_order_id} is unresolved at the broker")
            continue

        imported = ZERO
        for fill in broker.list_fills(order.client_order_id):
            imported += fill.qty
            storage.save_fill(fill)
            if ledger.apply_fill(fill):
                result.new_fills.append(fill)
        if imported != remote.filled_qty:
            # Keep the order open locally so the next pass fetches the rest.
            result.issues.append(f"order {order.client_order_id}: fill details are incomplete")
            continue
        storage.update_order(
            replace(order, status=remote.status, filled_qty=remote.filled_qty,
                    broker_order_id=remote.broker_order_id),
            now,
        )
