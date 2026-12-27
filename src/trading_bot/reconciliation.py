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
    for order in storage.working_orders():
        remote = broker.get_order(order.client_order_id)
        if remote is None:
            if order.is_ambiguous and now - order.created_at >= NOT_FOUND_GRACE:
                storage.update_order(replace(order, status=OrderStatus.NOT_FOUND), now)
            else:
                result.issues.append(f"order {order.client_order_id} is unresolved at the broker")
            continue

        unchanged = (order.status, order.filled_qty, order.broker_order_id) == (
            remote.status, remote.filled_qty, remote.broker_order_id
        )
        if unchanged:
            continue  # its fills were saved in the same transaction as this state
        fills = broker.list_fills(order.client_order_id) if remote.filled_qty else []
        complete = sum((f.qty for f in fills), ZERO) == remote.filled_qty
        # Fills and the order's new status are saved together. Otherwise a crash
        # could mark an order finished while one of its fills was missing.
        with storage.transaction():
            for fill in fills:
                storage.save_fill(fill)
            if complete:
                storage.update_order(
                    replace(order, status=remote.status, filled_qty=remote.filled_qty,
                            broker_order_id=remote.broker_order_id),
                    now,
                )
        # The in-memory ledger changes only after the database has committed.
        for fill in fills:
            if ledger.apply_fill(fill):
                result.new_fills.append(fill)
        if not complete:
            # Still open locally, so the next pass fetches the rest.
            result.issues.append(f"order {order.client_order_id}: fill details are incomplete")
