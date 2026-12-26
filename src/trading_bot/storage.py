"""Persistence interface and its SQLite implementation."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from .config import PROJECT_ROOT
from .models import Bar, Fill, Order, OrderStatus, OrderType, Side, Signal
from .portfolio import Position

MIGRATIONS = PROJECT_ROOT / "migrations" / "sqlite"


class DuplicateOrderError(RuntimeError):
    """An order with this client_order_id was already recorded."""


@dataclass(frozen=True)
class DailyRecord:
    session_date: date
    baseline_equity: Decimal
    ending_equity: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    loss_locked: bool


@dataclass(frozen=True)
class RiskEvent:
    kind: str
    severity: str
    symbol: str | None
    message: str
    occurred_at: datetime


class Storage(Protocol):
    """All reads and writes are scoped to one strategy ledger."""

    def start_run(self, run_id: str, mode: str, now: datetime) -> None: ...
    def finish_run(self, run_id: str, status: str, now: datetime) -> None: ...
    def save_bars(self, run_id: str, bars: Iterable[Bar]) -> None: ...
    def save_signal(self, run_id: str, signal: Signal, now: datetime) -> None: ...
    def insert_order(self, run_id: str, order: Order) -> None: ...
    def update_order(self, order: Order, now: datetime) -> None: ...
    def get_order(self, client_order_id: str) -> Order | None: ...
    def orders(self) -> list[Order]: ...
    def save_fill(self, fill: Fill) -> bool: ...
    def fills(self) -> list[Fill]: ...
    def save_snapshot(self, run_id: str, p: Position, mark: Decimal, now: datetime) -> None: ...
    def last_peak(self, symbol: str, opened_at: datetime) -> Decimal | None: ...
    def get_daily(self, day: date) -> DailyRecord | None: ...
    def previous_daily(self, day: date) -> DailyRecord | None: ...
    def save_daily(self, record: DailyRecord, now: datetime) -> None: ...
    def save_event(self, run_id: str, event: RiskEvent) -> None: ...
    def events(self, run_id: str) -> list[RiskEvent]: ...
    def close(self) -> None: ...


def _ts(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("refusing to store a naive datetime")
    return value.astimezone(UTC).isoformat()


class SQLiteStorage:
    def __init__(self, path: Path | str, strategy_id: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.strategy_id = strategy_id
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._migrate()

    def _migrate(self) -> None:
        self._db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
        done = {row["name"] for row in self._db.execute("SELECT name FROM schema_migrations")}
        files = sorted(MIGRATIONS.glob("*.sql"))
        if not files:
            raise RuntimeError(f"No migrations in {MIGRATIONS}; use an editable install")
        for file in files:
            if file.name not in done:
                # One transaction, so a failed migration leaves nothing behind.
                self._db.executescript(
                    f"BEGIN;\n{file.read_text(encoding='utf-8')}\n"
                    f"INSERT INTO schema_migrations VALUES ('{file.name}');\nCOMMIT;"
                )

    def _write(self, sql: str, values: tuple[Any, ...]) -> int:
        with self._db:
            return self._db.execute(sql, values).rowcount

    def start_run(self, run_id: str, mode: str, now: datetime) -> None:
        self._write(
            "INSERT INTO strategy_runs VALUES (?, ?, ?, ?, NULL, 'RUNNING')",
            (run_id, self.strategy_id, mode, _ts(now)),
        )

    def finish_run(self, run_id: str, status: str, now: datetime) -> None:
        self._write(
            "UPDATE strategy_runs SET status = ?, finished_at = ? WHERE run_id = ?",
            (status, _ts(now), run_id),
        )

    def save_bars(self, run_id: str, bars: Iterable[Bar]) -> None:
        with self._db:
            self._db.executemany(
                "INSERT OR IGNORE INTO market_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (b.symbol, _ts(b.start), _ts(b.end), str(b.open), str(b.high), str(b.low),
                     str(b.close), b.volume, run_id)
                    for b in bars
                ],
            )

    def save_signal(self, run_id: str, signal: Signal, now: datetime) -> None:
        self._write(
            "INSERT OR IGNORE INTO signals (strategy_id, run_id, symbol, bar_end, action, price,"
            " reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.strategy_id, run_id, signal.symbol, _ts(signal.bar_end), signal.action,
             str(signal.price), signal.reason, _ts(now)),
        )

    def insert_order(self, run_id: str, order: Order) -> None:
        limit = None if order.limit_price is None else str(order.limit_price)
        try:
            self._write(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (order.client_order_id, order.broker_order_id, self.strategy_id, run_id,
                 order.session_date.isoformat(), order.symbol, order.side, order.order_type,
                 str(order.qty), limit, str(order.filled_qty), order.status, order.reason,
                 _ts(order.created_at), _ts(order.created_at)),
            )
        except sqlite3.IntegrityError as exc:
            if self.get_order(order.client_order_id):
                raise DuplicateOrderError(order.client_order_id) from exc
            raise

    def update_order(self, order: Order, now: datetime) -> None:
        self._write(
            "UPDATE orders SET broker_order_id = ?, filled_qty = ?, status = ?, updated_at = ?"
            " WHERE client_order_id = ?",
            (order.broker_order_id, str(order.filled_qty), order.status, _ts(now),
             order.client_order_id),
        )

    def get_order(self, client_order_id: str) -> Order | None:
        row = self._db.execute(
            "SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,)
        ).fetchone()
        return _order(row) if row else None

    def orders(self) -> list[Order]:
        rows = self._db.execute(
            "SELECT * FROM orders WHERE strategy_id = ? ORDER BY created_at, rowid",
            (self.strategy_id,),
        )
        return [_order(row) for row in rows]

    def save_fill(self, fill: Fill) -> bool:
        return 1 == self._write(
            "INSERT INTO fills VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (fill_id) DO NOTHING",
            (fill.fill_id, fill.client_order_id, self.strategy_id, fill.symbol, fill.side,
             str(fill.qty), str(fill.price), _ts(fill.filled_at)),
        )

    def fills(self) -> list[Fill]:
        rows = self._db.execute(
            "SELECT * FROM fills WHERE strategy_id = ? ORDER BY filled_at, rowid",
            (self.strategy_id,),
        )
        return [
            Fill(r["fill_id"], r["client_order_id"], r["symbol"], Side(r["side"]),
                 Decimal(r["qty"]), Decimal(r["price"]), datetime.fromisoformat(r["filled_at"]))
            for r in rows
        ]

    def save_snapshot(self, run_id: str, p: Position, mark: Decimal, now: datetime) -> None:
        self._write(
            "INSERT INTO positions_snapshots (strategy_id, run_id, symbol, qty, avg_price,"
            " mark_price, peak_price, opened_at, captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.strategy_id, run_id, p.symbol, str(p.qty), str(p.avg_price), str(mark),
             str(p.peak_price), _ts(p.opened_at), _ts(now)),
        )

    def last_peak(self, symbol: str, opened_at: datetime) -> Decimal | None:
        row = self._db.execute(
            "SELECT peak_price FROM positions_snapshots WHERE strategy_id = ? AND symbol = ?"
            " AND opened_at = ? ORDER BY id DESC LIMIT 1",
            (self.strategy_id, symbol, _ts(opened_at)),
        ).fetchone()
        return Decimal(row["peak_price"]) if row else None

    def get_daily(self, day: date) -> DailyRecord | None:
        return self._daily("session_date = ?", day)

    def previous_daily(self, day: date) -> DailyRecord | None:
        return self._daily("session_date < ?", day)

    def _daily(self, condition: str, day: date) -> DailyRecord | None:
        row = self._db.execute(
            f"SELECT * FROM daily_performance WHERE strategy_id = ? AND {condition}"
            " ORDER BY session_date DESC LIMIT 1",
            (self.strategy_id, day.isoformat()),
        ).fetchone()
        if not row:
            return None
        return DailyRecord(
            date.fromisoformat(row["session_date"]), Decimal(row["baseline_equity"]),
            Decimal(row["ending_equity"]), Decimal(row["realized_pnl"]),
            Decimal(row["unrealized_pnl"]), bool(row["loss_locked"]),
        )

    def save_daily(self, record: DailyRecord, now: datetime) -> None:
        # The baseline is written once per session and the lock never clears,
        # so restarting cannot reset the daily loss threshold.
        self._write(
            "INSERT INTO daily_performance VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (strategy_id, session_date) DO UPDATE SET"
            " ending_equity = excluded.ending_equity, realized_pnl = excluded.realized_pnl,"
            " unrealized_pnl = excluded.unrealized_pnl, updated_at = excluded.updated_at,"
            " loss_locked = MAX(loss_locked, excluded.loss_locked)",
            (self.strategy_id, record.session_date.isoformat(), str(record.baseline_equity),
             str(record.ending_equity), str(record.realized_pnl), str(record.unrealized_pnl),
             int(record.loss_locked), _ts(now)),
        )

    def save_event(self, run_id: str, event: RiskEvent) -> None:
        self._write(
            "INSERT INTO risk_events (strategy_id, run_id, kind, severity, symbol, message,"
            " occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.strategy_id, run_id, event.kind, event.severity, event.symbol, event.message,
             _ts(event.occurred_at)),
        )

    def events(self, run_id: str) -> list[RiskEvent]:
        rows = self._db.execute("SELECT * FROM risk_events WHERE run_id = ? ORDER BY id", (run_id,))
        return [
            RiskEvent(r["kind"], r["severity"], r["symbol"], r["message"],
                      datetime.fromisoformat(r["occurred_at"]))
            for r in rows
        ]

    def close(self) -> None:
        self._db.close()


def _order(r: sqlite3.Row) -> Order:
    return Order(
        client_order_id=r["client_order_id"],
        symbol=r["symbol"],
        side=Side(r["side"]),
        order_type=OrderType(r["order_type"]),
        qty=Decimal(r["qty"]),
        limit_price=None if r["limit_price"] is None else Decimal(r["limit_price"]),
        session_date=date.fromisoformat(r["session_date"]),
        created_at=datetime.fromisoformat(r["created_at"]),
        reason=r["reason"],
        status=OrderStatus(r["status"]),
        broker_order_id=r["broker_order_id"],
        filled_qty=Decimal(r["filled_qty"]),
    )
