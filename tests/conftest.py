"""Shared fixtures.

Set TEST_DATABASE_URL to a superuser URL on a LOCAL PostgreSQL server to also run
everything against PostgreSQL. A temporary database is created there and dropped
afterwards. Remote hosts are refused, so tests cannot touch a Supabase project.
"""

from __future__ import annotations

import os
import uuid

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from trading_bot.broker import MockBroker
from trading_bot.config import PROJECT_ROOT, load_settings
from trading_bot.engine import TradingEngine
from trading_bot.market_data import InMemoryMarketData, make_bars
from trading_bot.scheduler import SimulatedClock, StaticNyseCalendar, adjacent_session
from trading_bot.postgres_storage import PostgresStorage
from trading_bot.storage import SQLiteStorage

TEST_CONFIG = PROJECT_ROOT / "tests" / "settings.yaml"
FIVE = timedelta(minutes=5)
DAY = date(2026, 6, 16)
# Buy signal on session bar index 4 (09:55); its order fills on the next bar.
DIP = ["100", "97", "94", "94", "96"]


MIGRATIONS = sorted((PROJECT_ROOT / "migrations" / "postgres").glob("*.sql"))
# The parts of a Supabase project that the migration depends on, including its
# default of granting everything on new tables to the public API roles.
SUPABASE_ROLES = """
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'anon') THEN
    CREATE ROLE anon NOLOGIN;
    CREATE ROLE authenticated NOLOGIN;
    CREATE ROLE service_role NOLOGIN BYPASSRLS;
    CREATE ROLE test_owner LOGIN CREATEROLE BYPASSRLS PASSWORD 'owner-pw';
    CREATE ROLE test_bot LOGIN NOINHERIT PASSWORD 'bot-pw';
    GRANT anon, authenticated, service_role TO test_owner WITH ADMIN OPTION;
    GRANT service_role TO test_bot;
  END IF;
END $$;
"""


@pytest.fixture(scope="session")
def pg_urls():
    """(owner URL, bot URL) for a migrated temporary database."""
    admin_url = os.environ.get("TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("TEST_DATABASE_URL is not set")
    options = conninfo_to_dict(admin_url)
    if options.get("host") not in ("localhost", "127.0.0.1", "::1"):
        pytest.exit("TEST_DATABASE_URL must be a local server, never Supabase", 1)
    name = f"trading_bot_test_{uuid.uuid4().hex[:12]}"

    def url(user, password):
        return f"postgresql://{user}:{password}@{options['host']}:{options.get('port', 5432)}/{name}"

    owner, bot = url("test_owner", "owner-pw"), url("test_bot", "bot-pw")
    with psycopg.connect(admin_url, autocommit=True) as admin:
        with admin.transaction():  # parallel test processes share the server's roles
            admin.execute("SELECT pg_advisory_xact_lock(4242)")
            admin.execute(SUPABASE_ROLES)
        admin.execute(f"CREATE DATABASE {name} OWNER test_owner")
        try:
            with psycopg.connect(owner, autocommit=True) as db:
                db.execute("GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role")
                for kind in ("TABLES", "SEQUENCES"):
                    db.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON {kind}"
                               " TO anon, authenticated, service_role")
                for migration in MIGRATIONS:
                    db.execute(migration.read_text(encoding="utf-8"))
            yield owner, bot
        finally:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def open_storage(request, tmp_path):
    """Open storage for a strategy; calling it again reopens the same data."""
    if request.param == "postgres":
        _, url = request.getfixturevalue("pg_urls")
        opener = lambda strategy: PostgresStorage(url, strategy)  # noqa: E731
    else:
        opener = lambda strategy: SQLiteStorage(tmp_path / "t.db", strategy)  # noqa: E731
    opened = []

    def build(strategy):
        opened.append(opener(strategy))
        return opened[-1]

    yield build
    for storage in opened:
        storage.close()


@pytest.fixture
def settings(tmp_path):
    base = load_settings(TEST_CONFIG)
    return replace(
        base,
        storage=replace(base.storage, sqlite_path=tmp_path / "t.db",
                        kill_switch_path=tmp_path / "KILL"),
    )


class Harness:
    """Drives an engine bar by bar; `restart` keeps the broker and database."""

    def __init__(self, settings, open_storage, closes, day=DAY):
        self.settings = settings
        self.open_storage = open_storage
        self.strategy_id = f"test-{uuid.uuid4().hex}"
        self.calendar = StaticNyseCalendar()
        self.data = InMemoryMarketData({})
        self.clock = SimulatedClock(self.calendar.session(day).open - timedelta(minutes=30))
        self.broker = MockBroker(self.data, self.clock)
        self.runs = 0
        self.open_day(day, closes)

    def open_day(self, day, closes):
        self.session = self.calendar.session(day)
        previous = adjacent_session(self.calendar, day, -1)
        self.bar = 0
        for symbol, path in closes.items():
            path = [Decimal(p) for p in path]
            path += [path[-1]] * (78 - len(path))
            self.data.bars[symbol] = make_bars(
                symbol, previous.close - 25 * FIVE, [path[0]] * 25, FIVE
            ) + make_bars(symbol, self.session.open, path, FIVE)
        self.clock.set(self.session.open - timedelta(minutes=30))
        self.start()

    def start(self):
        self.runs += 1
        self.storage = self.open_storage(self.strategy_id)
        self.engine = TradingEngine(
            self.settings, self.session, self.clock, self.calendar, self.data, self.broker,
            self.storage, self.strategy_id, f"{self.strategy_id}-run-{self.runs}",
        )
        self.engine.startup()

    def restart(self):
        self.storage.close()  # simulates a crash: no shutdown()
        self.start()

    def run(self, bars):
        for _ in range(bars):
            self.bar += 1
            self.clock.set(self.session.open + self.bar * FIVE)
            self.broker.advance(self.clock.now())
            if self.clock.now() >= self.session.close:
                self.broker.expire_day_orders()
            self.engine.step()

    def orders(self, purpose=None):
        return [o for o in self.storage.orders() if purpose is None or o.purpose == purpose]

    def kinds(self):
        return [e.kind for e in self.storage.events(self.engine.run_id)]


@pytest.fixture
def harness(settings, open_storage):

    def build(closes, cfg=settings, **kwargs):
        return Harness(cfg, open_storage, closes, **kwargs)

    return build
