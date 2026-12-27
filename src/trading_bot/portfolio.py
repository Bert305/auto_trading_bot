"""Virtual strategy ledger, derived only from actual fills.

It is separate from the brokerage account, so a larger paper balance or margin
buying power can never raise what the strategy may spend.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from .models import ZERO, Fill, Side
from .scheduler import ET


class LedgerError(RuntimeError):
    """A fill would make the ledger impossible (negative cash or a short)."""


@dataclass
class Position:
    symbol: str
    qty: Decimal
    cost: Decimal
    opened_at: datetime
    peak_price: Decimal

    @property
    def avg_price(self) -> Decimal:
        return self.cost / self.qty


class Ledger:
    def __init__(self, initial_cash: Decimal, settles_on: Callable[[date], date]) -> None:
        self.cash = initial_cash  # settled plus unsettled
        self.positions: dict[str, Position] = {}
        self.realized_by_date: dict[date, Decimal] = {}
        self._settles_on = settles_on
        self._sales: list[tuple[date, Decimal]] = []  # (settlement date, proceeds)
        self._seen: set[str] = set()

    def apply_fill(self, fill: Fill) -> bool:
        """Apply a fill once. Returns False if it was already applied."""
        if fill.fill_id in self._seen:
            return False
        amount = fill.qty * fill.price
        position = self.positions.get(fill.symbol)
        if fill.side is Side.BUY:
            if amount > self.cash:
                raise LedgerError(f"fill {fill.fill_id} costs {amount}, more than cash {self.cash}")
            self.cash -= amount
            if position:
                position.qty += fill.qty
                position.cost += amount
                position.peak_price = max(position.peak_price, fill.price)
            else:
                self.positions[fill.symbol] = Position(
                    fill.symbol, fill.qty, amount, fill.filled_at, fill.price
                )
        else:
            if not position or fill.qty > position.qty:
                raise LedgerError(f"fill {fill.fill_id} sells more {fill.symbol} than is held")
            trade_date = fill.filled_at.astimezone(ET).date()
            settles = self._settles_on(trade_date)  # may fail, so before any change
            cost = position.cost * fill.qty / position.qty
            self.cash += amount
            self._sales.append((settles, amount))
            self.realized_by_date[trade_date] = (
                self.realized_by_date.get(trade_date, ZERO) + amount - cost
            )
            position.qty -= fill.qty
            position.cost -= cost
            if position.qty == 0:
                del self.positions[fill.symbol]
        self._seen.add(fill.fill_id)
        return True

    def unsettled_cash(self, today: date) -> Decimal:
        return sum((amount for settles, amount in self._sales if settles > today), ZERO)

    def settled_cash(self, today: date) -> Decimal:
        return self.cash - self.unsettled_cash(today)

    def unrealized(self, marks: Mapping[str, Decimal]) -> Decimal:
        return sum((p.qty * marks[s] - p.cost for s, p in self.positions.items()), ZERO)

    def equity(self, marks: Mapping[str, Decimal]) -> Decimal:
        return self.cash + sum((p.qty * marks[s] for s, p in self.positions.items()), ZERO)
