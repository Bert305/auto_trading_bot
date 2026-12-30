"""Supabase (PostgreSQL) storage over a direct database connection.

Why not the supabase-py client: its web API sends NUMERIC values as JSON
numbers, which Python reads as inexact floats, and it cannot group several
writes into one transaction. psycopg returns Decimal and supports both.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from .config import ConfigError
from .storage import SqlStorage, StorageError, StorageUnavailable, require_aware

DB_URL_VARIABLE = "SUPABASE_DB_URL"
DB_ROLE = "service_role"
TABLES = (
    "strategy_runs", "market_bars", "signals", "orders", "fills",
    "positions_snapshots", "daily_performance", "risk_events",
)
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def database_url_from_env() -> str:
    url = os.environ.get(DB_URL_VARIABLE, "").strip()
    if not url:
        raise ConfigError(
            f"{DB_URL_VARIABLE} is not set. Add it to .env (see README.md), "
            "or run offline with --storage sqlite"
        )
    return url


def connection_options(url: str) -> dict[str, Any]:
    """Validate the URL. Error messages never contain any part of it."""
    try:
        options = conninfo_to_dict(url)
    except psycopg.Error:
        options = {}
    host, port = str(options.get("host") or ""), str(options.get("port") or "5432")
    if (
        not all(options.get(k) for k in ("user", "password", "dbname"))
        or not host or "@" in host or not port.isdigit()
    ):
        # `from None` matters: the original error can quote pieces of the password.
        raise ConfigError(
            f"{DB_URL_VARIABLE} is not a complete postgresql:// URL. "
            "Symbols in the password must be percent-encoded (for example @ becomes %40)"
        ) from None
    if port == "6543":
        raise ConfigError(
            "Port 6543 is the transaction pooler, which does not keep session settings. "
            "Use the session pooler on port 5432"
        )
    if host not in _LOCAL_HOSTS and options.get("sslmode") not in ("verify-ca", "verify-full"):
        options["sslmode"] = "require"  # never fall back to an unencrypted connection
    return options


class PostgresStorage(SqlStorage):
    _insertion_order = "seq"

    def __init__(self, url: str, strategy_id: str, read_only: bool = False) -> None:
        super().__init__(strategy_id)
        self._read_only = read_only
        self._options = connection_options(url)
        self._db = self._connect()
        try:
            self._check_schema()
        except BaseException:
            self._db.close()
            raise

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        try:
            db = psycopg.connect(
                **{
                    "connect_timeout": 10, "keepalives_idle": 30, "keepalives_interval": 10,
                    "keepalives_count": 3,
                    "application_name": "trading-bot", **self._options,
                },
                autocommit=True,  # one statement, one commit, unless in transaction()
                row_factory=dict_row,
            )
        except psycopg.Error as exc:
            raise StorageUnavailable(f"cannot connect: {_first_line(exc)}") from None
        try:
            db.execute("SET search_path = public")
            db.execute("SET statement_timeout = '15s'")
            # From here on only the privileges granted to this role apply.
            db.execute(f"SET ROLE {DB_ROLE}")
            if self._read_only:  # PostgreSQL itself then refuses every write
                db.execute("SET default_transaction_read_only = on")
        except psycopg.Error as exc:
            db.close()
            kind = StorageUnavailable if _is_connection_problem(exc) else StorageError
            raise kind(f"cannot set up a session as {DB_ROLE}: {_first_line(exc)}") from None
        return db

    def _check_schema(self) -> None:
        found = {
            row["relname"]
            for row in self._run(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace"
                " AND relkind = 'r' AND relrowsecurity"
            )
        }
        if missing := set(TABLES) - found:
            raise StorageError(
                f"tables missing or without row level security: {', '.join(sorted(missing))}. "
                "Run migrations/postgres/001_initial.sql in the Supabase SQL Editor"
            )
        # Every later migration adds at least one thing that can be checked here.
        if not self._run(
            "SELECT 1 AS ok FROM pg_attribute WHERE attrelid = 'public.orders'::regclass"
            " AND attname = 'purpose' AND NOT attisdropped"
        ).fetchone():
            raise StorageError(
                "the database is out of date. "
                "Run migrations/postgres/002_protective_orders.sql in the Supabase SQL Editor"
            )

    def _run(self, sql: str, values: Sequence[Any] = ()) -> psycopg.Cursor[dict[str, Any]]:
        with _translate_errors():
            return self._db.execute(sql.replace("?", "%s"), [_to_postgres(v) for v in values])

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with _translate_errors(), self._db.transaction():
            yield

    def ensure_connected(self) -> None:
        """Check the connection, replacing it once if it has dropped.

        Individual writes are never retried: a dropped connection cannot tell us
        whether the write was saved.
        """
        try:
            self._run("SELECT 1")
        except StorageUnavailable:
            self._db.close()
            self._db = self._connect()

    def close(self) -> None:
        self._db.close()

    def security_report(self) -> list[tuple[str, bool]]:
        """Read-only checks of the live setup, as (description, passed)."""
        role = self._run(
            "SELECT current_user AS name, session_user AS login, rolsuper"
            " FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        assert role
        checks = [(f"acting as {DB_ROLE}, not a superuser",
                   role["name"] == DB_ROLE and not role["rolsuper"]),
                  ("login is a dedicated role, not the database owner",
                   role["login"] != "postgres")]
        privileges = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
        open_to_public, destructive = [], []
        for table in TABLES:
            for privilege in privileges:
                # Column-level grants do not show up in a table-level check.
                check = (
                    "has_any_column_privilege"
                    if privilege in ("SELECT", "INSERT", "UPDATE")
                    else "has_table_privilege"
                )
                for who in ("anon", "authenticated"):
                    if self._flag(f"{check}(?, ?, ?)", who, f"public.{table}", privilege):
                        open_to_public.append(f"{who} {privilege} {table}")
            for privilege in ("UPDATE", "DELETE", "TRUNCATE"):
                if self._flag("has_table_privilege(?, ?, ?)", DB_ROLE, f"public.{table}", privilege):
                    destructive.append(f"{privilege} {table}")
        policies = self._run(
            "SELECT count(*) AS n FROM pg_policies WHERE schemaname = 'public'"
            " AND tablename = ANY(?)", (list(TABLES),)
        ).fetchone()
        assert policies
        return [
            ("row level security is on for all 8 tables", True),  # else __init__ raised
            *checks,
            ("anon and authenticated have no table access" + _list(open_to_public),
             not open_to_public),
            (f"{DB_ROLE} cannot delete, truncate or rewrite whole rows" + _list(destructive),
             not destructive),
            ("no row level security policies open the tables", policies["n"] == 0),
        ]

    def _flag(self, expression: str, *values: str) -> bool:
        row = self._run(f"SELECT {expression} AS ok", values).fetchone()
        assert row
        return bool(row["ok"])


def _list(items: list[str]) -> str:
    return f" (found: {', '.join(items)})" if items else ""


def _to_postgres(value: Any) -> Any:
    if isinstance(value, datetime):
        return require_aware(value)
    if isinstance(value, float):
        raise TypeError("floats are inexact; use Decimal")
    if isinstance(value, Decimal) and not value.is_finite():
        raise StorageError("refusing to store a non-finite number")
    return value.value if isinstance(value, Enum) else value


def _is_connection_problem(exc: psycopg.Error) -> bool:
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


def _first_line(exc: Exception) -> str:
    return (str(exc).strip() or type(exc).__name__).splitlines()[0]


@contextmanager
def _translate_errors() -> Iterator[None]:
    try:
        yield
    except psycopg.Error as exc:
        kind = StorageUnavailable if _is_connection_problem(exc) else StorageError
        raise kind(_first_line(exc)) from exc
