"""Storage contract (both databases) and the PostgreSQL security rules."""

import os
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal as D

import psycopg
import pytest
from conftest import MIGRATIONS

from trading_bot.config import PROJECT_ROOT, ConfigError
from trading_bot.models import Fill, Order, OrderStatus, OrderType, Purpose, Side
from trading_bot.postgres_storage import TABLES, PostgresStorage, connection_options
from trading_bot.storage import DailyRecord, DuplicateOrderError, SQLiteStorage, StorageError

AT = datetime(2026, 6, 16, 15, 0, tzinfo=UTC)
DAY = date(2026, 6, 16)
# Neither fits in a float or in a typical NUMERIC(20, 8) column.
QTY, PRICE = D("0.519804123456789012345"), D("96.01920000000000000000000001")


def order(client_id):
    return Order(client_id, "X", Side.BUY, OrderType.LIMIT, QTY, PRICE, DAY, AT, "why",
                 Purpose.ENTRY)


def stop(client_id, status=OrderStatus.ACCEPTED):
    return Order(client_id, "X", Side.SELL, OrderType.STOP, QTY, None, DAY, AT, "why",
                 Purpose.STOP, stop_price=PRICE, status=status)


@pytest.fixture
def store(open_storage):
    storage = open_storage(f"s-{uuid.uuid4().hex}")
    storage.start_run(storage.strategy_id, "dry_run", AT)  # run ID = strategy ID here
    return storage


def test_values_round_trip_exactly(store):
    sid = store.strategy_id
    fill = Fill(f"f-{sid}", f"o-{sid}", "X", Side.BUY, QTY, PRICE, AT)
    store.insert_order(sid, order(f"o-{sid}"))
    store.save_fill(fill)
    record = DailyRecord(DAY, D("200"), D("192.7912345678901234567891"), D("-7.21"), D("0"), False)
    store.save_daily(record, AT)
    assert store.orders() == [order(f"o-{sid}")]
    assert store.fills() == [fill]
    assert store.get_daily(DAY) == record


def test_orders_and_fills_are_recorded_once(store):
    sid = store.strategy_id
    store.insert_order(sid, order(f"o-{sid}"))
    with pytest.raises(DuplicateOrderError):
        store.insert_order(sid, order(f"o-{sid}"))
    fill = Fill(f"f-{sid}", f"o-{sid}", "X", Side.BUY, QTY, PRICE, AT)
    assert store.save_fill(fill) and not store.save_fill(fill)
    assert len(store.orders()) == len(store.fills()) == 1


def test_only_one_working_sell_per_symbol(store):
    sid = store.strategy_id
    store.insert_order(sid, stop(f"a-{sid}"))
    assert store.working_orders() == [stop(f"a-{sid}")]
    with pytest.raises(StorageError):
        store.insert_order(sid, stop(f"b-{sid}"))
    store.update_order(stop(f"a-{sid}", OrderStatus.CANCELED), AT)
    store.insert_order(sid, stop(f"b-{sid}"))
    assert [o.client_order_id for o in store.working_orders()] == [f"b-{sid}"]


def test_failed_transaction_saves_nothing(store):
    sid = store.strategy_id
    store.insert_order(sid, order(f"o-{sid}"))
    with pytest.raises(ZeroDivisionError), store.transaction():
        store.save_fill(Fill(f"f-{sid}", f"o-{sid}", "X", Side.BUY, QTY, PRICE, AT))
        raise ZeroDivisionError
    assert store.fills() == []


def test_loss_lock_and_baseline_cannot_be_reset(store):
    store.save_daily(DailyRecord(DAY, D(200), D(194), D(-6), D(0), True), AT)
    store.save_daily(DailyRecord(DAY, D(999), D(195), D(-5), D(0), False), AT)
    saved = store.get_daily(DAY)
    assert saved.loss_locked and saved.baseline_equity == 200 and saved.ending_equity == 195


def test_naive_datetimes_are_refused(store):
    with pytest.raises(ValueError):
        store.finish_run("x", "COMPLETED", datetime(2026, 1, 1))


OLD_ROWS = """
INSERT INTO strategy_runs (run_id, strategy_id, mode, started_at, status)
    VALUES ('r', 's', 'dry_run', '2026-06-16T14:00:00+00:00', 'COMPLETED');
INSERT INTO orders (client_order_id, strategy_id, run_id, session_date, symbol, side, order_type,
                    qty, limit_price, filled_qty, status, reason, created_at, updated_at) VALUES
    ('o1', 's', 'r', '2026-06-16', 'X', 'BUY', 'LIMIT', '1', '10', '1', 'FILLED', '',
     '2026-06-16T14:00:00+00:00', '2026-06-16T14:00:00+00:00'),
    ('o2', 's', 'r', '2026-06-16', 'X', 'SELL', 'MARKET', '1', NULL, '1', 'FILLED', '',
     '2026-06-16T14:05:00+00:00', '2026-06-16T14:05:00+00:00');
INSERT INTO fills (fill_id, client_order_id, strategy_id, symbol, side, qty, price, filled_at)
    VALUES ('f1', 'o1', 's', 'X', 'BUY', '1', '10', '2026-06-16T14:00:00+00:00');
"""


def test_sqlite_upgrade_keeps_existing_orders(tmp_path):
    path = tmp_path / "old.db"
    first = (PROJECT_ROOT / "migrations/sqlite/001_initial.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(path)) as db:
        db.executescript(first + OLD_ROWS + "CREATE TABLE schema_migrations (name TEXT);"
                         "INSERT INTO schema_migrations VALUES ('001_initial.sql');")
    with closing(SQLiteStorage(path, "s")) as storage:
        assert [o.purpose for o in storage.orders()] == [Purpose.ENTRY, Purpose.EXIT]
        assert len(storage.fills()) == 1
        assert storage._run("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(StorageError):  # foreign keys are enforced again
            storage.save_fill(Fill("f9", "missing", "X", Side.BUY, D(1), D(1), AT))


# --- connection URL ---------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "postgresql://bot:s3cr3t@host:6543/postgres",  # transaction pooler
        "postgresql://bot:s3cr3t@word@host:5432/postgres",
        "postgresql://bot:s3cr3t/word@host:5432/postgres",
        "postgresql://bot:s3cr3t%zz@host:5432/postgres",
        "postgresql://bot@host:5432/postgres",
        "https://s3cr3t.supabase.co",
    ],
)
def test_bad_urls_are_refused_without_leaking(url):
    with pytest.raises(ConfigError) as caught:
        connection_options(url)
    assert "s3cr3t" not in str(caught.value)


def test_remote_connections_require_encryption():
    base = "postgresql://bot:pw@db.example.com:5432/postgres"
    assert connection_options(base)["sslmode"] == "require"
    assert connection_options(base + "?sslmode=disable")["sslmode"] == "require"
    assert connection_options(base + "?sslmode=verify-full")["sslmode"] == "verify-full"


def test_both_migrations_define_the_same_tables():
    for backend in ("sqlite", "postgres"):
        sql = (PROJECT_ROOT / f"migrations/{backend}/001_initial.sql").read_text(encoding="utf-8")
        assert sql.count("CREATE TABLE ") == 8
        assert all(f"CREATE TABLE {t} " in sql.replace("public.", "") for t in TABLES)


# --- PostgreSQL only --------------------------------------------------------
pg = pytest.mark.postgres


@pytest.fixture
def pg_store(pg_urls):
    storage = PostgresStorage(pg_urls[1], f"s-{uuid.uuid4().hex}")
    storage.start_run(storage.strategy_id, "dry_run", AT)
    storage.insert_order(storage.strategy_id, order(f"o-{storage.strategy_id}"))
    yield storage
    storage.close()


@pg
def test_live_security_report_passes(pg_store):
    assert [text for text, passed in pg_store.security_report() if not passed] == []


@pg
def test_security_report_notices_a_public_grant(pg_urls, pg_store):
    with psycopg.connect(pg_urls[0], autocommit=True) as owner:
        owner.execute("GRANT SELECT (symbol) ON orders TO anon")
        try:
            assert any("anon SELECT orders" in t for t, ok in pg_store.security_report() if not ok)
        finally:
            owner.execute("REVOKE SELECT (symbol) ON orders FROM anon")


@pg
@pytest.mark.parametrize("role", ["anon", "authenticated"])
@pytest.mark.parametrize("table", TABLES)
def test_public_roles_are_locked_out(pg_urls, role, table):
    with psycopg.connect(pg_urls[0], autocommit=True) as db:
        db.execute(f"SET ROLE {role}")
        for sql in (f"SELECT 1 FROM {table}", f"INSERT INTO {table} DEFAULT VALUES",
                    f"DELETE FROM {table}"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute(sql)


@pg
def test_rls_hides_rows_even_if_a_grant_slips_in(pg_urls, pg_store):
    with psycopg.connect(pg_urls[0]) as db:  # rolled back below
        db.execute("GRANT SELECT ON orders TO anon")
        assert db.execute("SELECT count(*) FROM orders").fetchone()[0] > 0
        db.execute("SET LOCAL ROLE anon")
        assert db.execute("SELECT count(*) FROM orders").fetchone()[0] == 0
        db.rollback()


@pg
@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM fills", "TRUNCATE risk_events", "DROP TABLE orders",
        "UPDATE orders SET qty = 1", "UPDATE orders SET stop_price = 1", "UPDATE fills SET price = 1",
        "UPDATE daily_performance SET baseline_equity = 1",
    ],
)
def test_bot_cannot_rewrite_history(pg_store, sql):
    with pytest.raises(StorageError, match="permission denied|must be owner"):
        pg_store._run(sql)


@pg
@pytest.mark.parametrize(
    ("column", "value"),
    [("qty", "'NaN'"), ("qty", "0"), ("qty", "'Infinity'"), ("limit_price", "NULL"),
     ("limit_price", "'NaN'"), ("filled_qty", "'NaN'"), ("filled_qty", "2"),
     ("status", "'FILLED'"), ("side", "'SHORT'"), ("side", "'SELL'"), ("stop_price", "5"),
     ("order_type", "'STOP'"), ("time_in_force", "'IOC'"), ("purpose", "'EXIT'")],
)
def test_invalid_orders_are_refused_by_the_database(pg_store, column, value):
    values = {"client_order_id": "'bad'", "strategy_id": "'s'", "run_id": "?",
              "session_date": "'2026-06-16'", "symbol": "'X'", "side": "'BUY'",
              "order_type": "'LIMIT'", "qty": "1", "limit_price": "10", "filled_qty": "0",
              "status": "'ACCEPTED'", "reason": "''", "purpose": "'ENTRY'", "created_at": "now()", "updated_at": "now()"}
    sql = "INSERT INTO orders ({}) VALUES ({})"
    with pytest.raises(StorageError, match="check constraint"):
        changed = {**values, column: value}
        pg_store._run(sql.format(", ".join(changed), ", ".join(changed.values())),
                      (pg_store.strategy_id,))
    with pytest.raises(ZeroDivisionError), pg_store.transaction():  # the unchanged row is valid
        pg_store._run(sql.format(", ".join(values), ", ".join(values.values())),
                      (pg_store.strategy_id,))
        raise ZeroDivisionError


@pg
def test_live_mode_is_refused_by_the_database(pg_store):
    with pytest.raises(StorageError, match="check constraint"):
        pg_store.start_run("live-run", "live", AT)


@pg
def test_missing_migration_is_explained(pg_urls):
    with psycopg.connect(pg_urls[0], autocommit=True) as owner:
        owner.execute("ALTER TABLE fills DISABLE ROW LEVEL SECURITY")
        try:
            with pytest.raises(StorageError, match="fills.*001_initial.sql"):
                PostgresStorage(pg_urls[1], "x")
        finally:
            owner.execute("ALTER TABLE fills ENABLE ROW LEVEL SECURITY")


@pg
def test_second_migration_keeps_existing_orders_and_is_required(pg_urls):
    first, second = (p.read_text(encoding="utf-8") for p in MIGRATIONS)
    name = f"trading_bot_test_{uuid.uuid4().hex[:12]}"
    admin_url = os.environ["TEST_DATABASE_URL"]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name} OWNER test_owner")
        try:
            owner_url, bot_url = (u.rsplit("/", 1)[0] + f"/{name}" for u in pg_urls)
            with psycopg.connect(owner_url, autocommit=True) as db:
                db.execute("GRANT USAGE ON SCHEMA public TO service_role")
                db.execute(first)
                db.execute(OLD_ROWS)
                with pytest.raises(StorageError, match="002_protective_orders.sql"):
                    PostgresStorage(bot_url, "s")
                db.execute(second)
            storage = PostgresStorage(bot_url, "s")
            assert [o.purpose for o in storage.orders()] == [Purpose.ENTRY, Purpose.EXIT]
            assert all(ok for _, ok in storage.security_report())
            storage.close()
        finally:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pg
def test_dropped_connection_is_replaced_and_stays_restricted(pg_urls, pg_store):
    with psycopg.connect(pg_urls[1], autocommit=True) as same_login:
        same_login.execute("SELECT pg_terminate_backend(%s)", (pg_store._db.info.backend_pid,))
    pg_store.ensure_connected()
    assert len(pg_store.orders()) == 1
    assert pg_store._run("SELECT current_user AS u").fetchone()["u"] == "service_role"


