"""Persistence interface, shared SQL, and the SQLite implementation.

The Supabase implementation is in postgres_storage.py. Both run the queries in
`SqlStorage`, so tests against SQLite exercise the same logic.
"""

from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from .config import PROJECT_ROOT
from .models import (
    Action,
    Bar,
    Fill,
    Order,
    OrderStatus,
    OrderType,
    Purpose,
    Side,
    Signal,
    TimeInForce,
)
from .portfolio import Position

MIGRATIONS = PROJECT_ROOT / "migrations" / "sqlite"
_WORKING = ", ".join(f"'{s}'" for s in OrderStatus if not s.is_terminal)


class StorageError(RuntimeError):
    """The database refused an operation or is set up incorrectly."""


class StorageUnavailable(StorageError):
    """The connection failed, so the last write may or may not have happened."""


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


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    strategy_id: str
    mode: str
    started_at: datetime
    finished_at: datetime | None
    status: str


class Storage(Protocol):
    """All reads and writes are scoped to one strategy ledger."""

    def ensure_connected(self) -> None:
        """Reconnect if needed, or raise StorageUnavailable."""
        ...

    def transaction(self) -> AbstractContextManager[None]:
        """Group writes so that either all of them are saved or none are."""
        ...

    def start_run(self, run_id: str, mode: str, now: datetime) -> None: ...
    def finish_run(self, run_id: str, status: str, now: datetime) -> None: ...
    def close_abandoned_runs(self) -> int: ...
    def save_bars(self, run_id: str, bars: Iterable[Bar]) -> None: ...
    def save_signal(self, run_id: str, signal: Signal, now: datetime) -> None: ...
    def insert_order(self, run_id: str, order: Order) -> None: ...
    def update_order(self, order: Order, now: datetime) -> None: ...
    def get_order(self, client_order_id: str) -> Order | None: ...
    def orders(self) -> list[Order]: ...
    def working_orders(self) -> list[Order]: ...
    def symbol_orders(self, symbol: str) -> list[Order]: ...
    def session_orders(self, day: date) -> list[Order]: ...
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


class SqlStorage(ABC):
    """Queries shared by both databases, written with `?` placeholders."""

    _insertion_order: str  # column giving the order in which rows were added

    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id

    @abstractmethod
    def _run(self, sql: str, values: Sequence[Any] = ()) -> Any:
        """Execute one statement and return its cursor."""

    @abstractmethod
    def transaction(self) -> AbstractContextManager[None]: ...

    @abstractmethod
    def ensure_connected(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    def start_run(self, run_id: str, mode: str, now: datetime) -> None:
        self._run(
            "INSERT INTO strategy_runs (run_id, strategy_id, mode, started_at, status)"
            " VALUES (?, ?, ?, ?, 'RUNNING')",
            (run_id, self.strategy_id, mode, now),
        )

    def finish_run(self, run_id: str, status: str, now: datetime) -> None:
        self._run(
            "UPDATE strategy_runs SET status = ?, finished_at = ? WHERE run_id = ?",
            (status, now, run_id),
        )

    def close_abandoned_runs(self) -> int:
        """Mark this ledger's unfinished runs. Their real end time is unknown, so it
        stays empty. Call this before start_run."""
        return self._run(
            "UPDATE strategy_runs SET status = 'INTERRUPTED'"
            " WHERE strategy_id = ? AND status = 'RUNNING'",
            (self.strategy_id,),
        ).rowcount

    def save_bars(self, run_id: str, bars: Iterable[Bar]) -> None:
        with self.transaction():
            for b in bars:
                self._run(
                    "INSERT INTO market_bars (symbol, bar_start, bar_end, open, high, low, close,"
                    " volume, run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (run_id, symbol, bar_start) DO NOTHING",
                    (b.symbol, b.start, b.end, b.open, b.high, b.low, b.close, b.volume, run_id),
                )

    def save_signal(self, run_id: str, signal: Signal, now: datetime) -> None:
        self._run(
            "INSERT INTO signals (strategy_id, run_id, symbol, bar_end, action, price,"
            " reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (strategy_id, symbol, bar_end, action) DO NOTHING",
            (self.strategy_id, run_id, signal.symbol, signal.bar_end, signal.action,
             signal.price, signal.reason, now),
        )

    def insert_order(self, run_id: str, order: Order) -> None:
        inserted = self._run(
            "INSERT INTO orders (client_order_id, broker_order_id, strategy_id, run_id,"
            " session_date, symbol, side, order_type, qty, limit_price, filled_qty, status,"
            " reason, created_at, updated_at, stop_price, time_in_force, purpose)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (client_order_id) DO NOTHING",
            (order.client_order_id, order.broker_order_id, self.strategy_id, run_id,
             order.session_date, order.symbol, order.side, order.order_type, order.qty,
             order.limit_price, order.filled_qty, order.status, order.reason,
             order.created_at, order.created_at, order.stop_price, order.time_in_force,
             order.purpose),
        )
        if inserted.rowcount != 1:
            raise DuplicateOrderError(order.client_order_id)

    def update_order(self, order: Order, now: datetime) -> None:
        self._run(
            "UPDATE orders SET broker_order_id = ?, filled_qty = ?, status = ?, updated_at = ?"
            " WHERE client_order_id = ?",
            (order.broker_order_id, order.filled_qty, order.status, now, order.client_order_id),
        )

    def get_order(self, client_order_id: str) -> Order | None:
        row = self._run(
            "SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,)
        ).fetchone()
        return _order(row) if row else None

    def orders(self) -> list[Order]:
        return self._orders("")

    def working_orders(self) -> list[Order]:
        return self._orders(f" AND status IN ({_WORKING})")

    def symbol_orders(self, symbol: str) -> list[Order]:
        return self._orders(" AND symbol = ?", symbol)

    def session_orders(self, day: date) -> list[Order]:
        return self._orders(" AND session_date = ?", day)

    def _orders(self, condition: str, *values: Any) -> list[Order]:
        """Oldest first."""
        rows = self._run(
            f"SELECT * FROM orders WHERE strategy_id = ?{condition}"
            f" ORDER BY created_at, {self._insertion_order}",
            (self.strategy_id, *values),
        )
        return [_order(row) for row in rows]

    def save_fill(self, fill: Fill) -> bool:
        """Record a fill once. Returns False if it was already recorded."""
        inserted = self._run(
            "INSERT INTO fills (fill_id, client_order_id, strategy_id, symbol, side, qty, price,"
            " filled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (fill_id) DO NOTHING",
            (fill.fill_id, fill.client_order_id, self.strategy_id, fill.symbol, fill.side,
             fill.qty, fill.price, fill.filled_at),
        )
        return inserted.rowcount == 1

    def fills(self) -> list[Fill]:
        rows = self._run(
            "SELECT * FROM fills WHERE strategy_id = ?"
            f" ORDER BY filled_at, {self._insertion_order}",
            (self.strategy_id,),
        )
        return [
            Fill(r["fill_id"], r["client_order_id"], r["symbol"], Side(r["side"]),
                 _dec(r["qty"]), _dec(r["price"]), _time(r["filled_at"]))
            for r in rows
        ]

    def save_snapshot(self, run_id: str, p: Position, mark: Decimal, now: datetime) -> None:
        self._run(
            "INSERT INTO positions_snapshots (strategy_id, run_id, symbol, qty, avg_price,"
            " mark_price, peak_price, opened_at, captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.strategy_id, run_id, p.symbol, p.qty, p.avg_price, mark, p.peak_price,
             p.opened_at, now),
        )

    def last_peak(self, symbol: str, opened_at: datetime) -> Decimal | None:
        row = self._run(
            "SELECT peak_price FROM positions_snapshots WHERE strategy_id = ? AND symbol = ?"
            " AND opened_at = ? ORDER BY id DESC LIMIT 1",
            (self.strategy_id, symbol, opened_at),
        ).fetchone()
        return _dec(row["peak_price"]) if row else None

    def get_daily(self, day: date) -> DailyRecord | None:
        return self._daily("session_date = ?", day)

    def previous_daily(self, day: date) -> DailyRecord | None:
        return self._daily("session_date < ?", day)

    def _daily(self, condition: str, day: date) -> DailyRecord | None:
        r = self._run(
            f"SELECT * FROM daily_performance WHERE strategy_id = ? AND {condition}"
            " ORDER BY session_date DESC LIMIT 1",
            (self.strategy_id, day),
        ).fetchone()
        return _daily_record(r) if r else None

    def save_daily(self, record: DailyRecord, now: datetime) -> None:
        # The baseline is written once per session and the lock never clears,
        # so restarting cannot reset the daily loss threshold.
        self._run(
            "INSERT INTO daily_performance (strategy_id, session_date, baseline_equity,"
            " ending_equity, realized_pnl, unrealized_pnl, loss_locked, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (strategy_id, session_date) DO UPDATE SET"
            " ending_equity = excluded.ending_equity, realized_pnl = excluded.realized_pnl,"
            " unrealized_pnl = excluded.unrealized_pnl, updated_at = excluded.updated_at,"
            " loss_locked = daily_performance.loss_locked OR excluded.loss_locked",
            (self.strategy_id, record.session_date, record.baseline_equity, record.ending_equity,
             record.realized_pnl, record.unrealized_pnl, record.loss_locked, now),
        )

    def save_event(self, run_id: str, event: RiskEvent) -> None:
        self._run(
            "INSERT INTO risk_events (strategy_id, run_id, kind, severity, symbol, message,"
            " occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.strategy_id, run_id, event.kind, event.severity, event.symbol, event.message,
             event.occurred_at),
        )

    def events(self, run_id: str) -> list[RiskEvent]:
        rows = self._run("SELECT * FROM risk_events WHERE run_id = ? ORDER BY id", (run_id,))
        return [
            RiskEvent(r["kind"], r["severity"], r["symbol"], r["message"], _time(r["occurred_at"]))
            for r in rows
        ]

    # --- used only by the dashboard ---

    def all_runs(self, limit: int) -> list[RunRecord]:
        """Newest first, across every ledger in the database."""
        rows = self._run("SELECT * FROM strategy_runs ORDER BY started_at DESC LIMIT ?", (limit,))
        return [_run_record(r) for r in rows]

    def ledger_runs(self, limit: int) -> list[RunRecord]:
        """Newest first, for this ledger only."""
        rows = self._run(
            "SELECT * FROM strategy_runs WHERE strategy_id = ? ORDER BY started_at DESC LIMIT ?",
            (self.strategy_id, limit),
        )
        return [_run_record(r) for r in rows]

    def recent_signals(self, limit: int) -> list[Signal]:
        rows = self._run(
            "SELECT * FROM signals WHERE strategy_id = ? ORDER BY id DESC LIMIT ?",
            (self.strategy_id, limit),
        )
        return [
            Signal(symbol=r["symbol"], bar_end=_time(r["bar_end"]), action=Action(r["action"]),
                   price=_dec(r["price"]), reason=r["reason"])
            for r in rows
        ]

    def recent_events(self, limit: int) -> list[RiskEvent]:
        rows = self._run(
            "SELECT * FROM risk_events WHERE strategy_id = ? ORDER BY id DESC LIMIT ?",
            (self.strategy_id, limit),
        )
        return [
            RiskEvent(r["kind"], r["severity"], r["symbol"], r["message"], _time(r["occurred_at"]))
            for r in rows
        ]

    def daily_history(self) -> list[tuple[DailyRecord, datetime]]:
        """Every session, oldest first, with the time it was last updated."""
        rows = self._run(
            "SELECT * FROM daily_performance WHERE strategy_id = ? ORDER BY session_date",
            (self.strategy_id,),
        )
        return [(_daily_record(r), _time(r["updated_at"])) for r in rows]

    def last_mark(self, symbol: str, opened_at: datetime) -> tuple[Decimal, datetime] | None:
        row = self._run(
            "SELECT mark_price, captured_at FROM positions_snapshots WHERE strategy_id = ?"
            " AND symbol = ? AND opened_at = ? ORDER BY id DESC LIMIT 1",
            (self.strategy_id, symbol, opened_at),
        ).fetchone()
        return (_dec(row["mark_price"]), _time(row["captured_at"])) if row else None


class SQLiteStorage(SqlStorage):
    """Offline storage for tests and development without Supabase."""

    _insertion_order = "rowid"

    def __init__(self, path: Path | str, strategy_id: str, read_only: bool = False) -> None:
        super().__init__(strategy_id)
        if read_only:
            if not Path(path).exists():
                raise StorageError(f"there is no local database yet at {path}")
            # SQLite itself refuses every write on this connection.
            uri = f"{Path(path).resolve().as_uri()}?mode=ro"
            self._db = sqlite3.connect(uri, uri=True, isolation_level=None)
            self._db.row_factory = sqlite3.Row
            return
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: each statement commits unless inside transaction().
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._migrate()
        # After migrating: rebuilding a table that others reference needs this off.
        self._db.execute("PRAGMA foreign_keys = ON")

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

    def _run(self, sql: str, values: Sequence[Any] = ()) -> sqlite3.Cursor:
        try:
            return self._db.execute(sql, [_to_sqlite(v) for v in values])
        except sqlite3.OperationalError as exc:  # locked, disk full, I/O error
            raise StorageUnavailable(f"SQLite: {exc}") from exc
        except sqlite3.Error as exc:
            raise StorageError(f"SQLite: {exc}") from exc

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._run("BEGIN IMMEDIATE")
        try:
            yield
            self._run("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def ensure_connected(self) -> None:
        self._run("SELECT 1")

    def close(self) -> None:
        self._db.close()


def _to_sqlite(value: Any) -> Any:
    """SQLite has no decimal or time types, so store exact text."""
    if isinstance(value, datetime):
        return require_aware(value).astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def require_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("refusing to store a naive datetime")
    return value


# SQLite returns text; PostgreSQL returns Decimal, datetime and date directly.
def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(value)


def _time(value: Any) -> datetime:
    return (value if isinstance(value, datetime) else datetime.fromisoformat(value)).astimezone(UTC)


def _day(value: Any) -> date:
    return value if isinstance(value, date) else date.fromisoformat(value)


def _run_record(r: Any) -> RunRecord:
    return RunRecord(
        r["run_id"], r["strategy_id"], r["mode"], _time(r["started_at"]),
        None if r["finished_at"] is None else _time(r["finished_at"]), r["status"],
    )


def _daily_record(r: Any) -> DailyRecord:
    return DailyRecord(
        _day(r["session_date"]), _dec(r["baseline_equity"]), _dec(r["ending_equity"]),
        _dec(r["realized_pnl"]), _dec(r["unrealized_pnl"]), bool(r["loss_locked"]),
    )


def _order(r: Any) -> Order:
    return Order(
        client_order_id=r["client_order_id"],
        symbol=r["symbol"],
        side=Side(r["side"]),
        order_type=OrderType(r["order_type"]),
        qty=_dec(r["qty"]),
        limit_price=None if r["limit_price"] is None else _dec(r["limit_price"]),
        session_date=_day(r["session_date"]),
        created_at=_time(r["created_at"]),
        reason=r["reason"],
        purpose=Purpose(r["purpose"]),
        stop_price=None if r["stop_price"] is None else _dec(r["stop_price"]),
        time_in_force=TimeInForce(r["time_in_force"]),
        status=OrderStatus(r["status"]),
        broker_order_id=r["broker_order_id"],
        filled_qty=_dec(r["filled_qty"]),
    )
