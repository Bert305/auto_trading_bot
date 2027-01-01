import json
import subprocess
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from conftest import DIP
from trading_bot.config import PROJECT_ROOT
from trading_bot.dashboard import actions, data
from trading_bot.main import dashboard_environment
from trading_bot.postgres_storage import PostgresStorage
from trading_bot.storage import SQLiteStorage, StorageError

APP = str(PROJECT_ROOT / "src" / "trading_bot" / "dashboard" / "app.py")


@pytest.fixture
def held(harness):
    """A session with one open position."""
    h = harness({"DEMO1": DIP})
    h.run(10)
    assert h.engine.ledger.positions
    return h


def view_of(h, now=None):
    return data._view(h.settings, h.storage, now or h.clock.now())


def test_numbers_match_the_engine(held):
    view = view_of(held)
    engine = held.engine
    assert view.cash == engine.ledger.cash
    assert view.equity == engine.ledger.equity(engine.marks) == engine.daily.ending_equity
    (p,) = view.positions
    assert p.qty == engine.ledger.positions["DEMO1"].qty and p.unrealized == view.unrealized
    assert p.protected and p.protection.startswith("Broker-held stop at $")
    assert view.signals and view.orders and view.runs[0].status == "RUNNING"
    assert not view.closed


def test_finished_trade_and_costs(held):
    held.run(68)  # to the close: the bot sells 10 minutes before
    held.engine.shutdown("COMPLETED")
    view = view_of(held)
    (trade,) = view.closed
    assert not view.positions and trade.pnl == view.realized == view.equity - 200
    assert "end of day" in trade.exit_reason
    cost = data.estimate_costs(view.fills)
    assert cost.sales == 1 and cost.fees == Decimal("0.02")
    assert cost.traded == trade.cost + trade.proceeds
    assert data.session_status(view, held.clock.now())[0] == "good"


def test_missing_stop_and_closed_market_are_flagged(held):
    (order,) = [o for o in held.storage.working_orders() if o.purpose == "STOP"]
    qty = order.qty
    assert data._protection("DEMO1", qty, [], True) == ("NO WORKING STOP", False)
    assert not data._protection("DEMO1", qty + 1, [order], True)[1]
    assert not view_of(held, held.session.close + timedelta(hours=1)).positions[0].protected


def test_a_quiet_or_crashed_bot_is_reported(held):
    view = view_of(held)
    now = held.clock.now()
    assert data.session_status(view, now)[0] == "good"
    level, text = data.session_status(view, now + timedelta(minutes=40))
    assert level == "critical" and "No update for 40 minutes" in text
    level, text = data.session_status(view, held.session.close + timedelta(hours=2))
    assert level == "critical" and "without closing" in text
    assert data.session_status(replace(view, runs=[]), now)[0] == "idle"


def test_the_database_refuses_writes(settings, request, tmp_path):
    SQLiteStorage(settings.storage.sqlite_path, "x").close()
    offline = replace(settings, storage=replace(settings.storage, backend="sqlite"))
    with closing(data.open_read_only(offline, "x")) as storage:
        with pytest.raises(StorageError, match="readonly"):
            storage.start_run("r", "paper", datetime(2026, 6, 16, tzinfo=UTC))
    with pytest.raises(StorageError, match="no local database"):
        SQLiteStorage(tmp_path / "missing.db", "x", read_only=True)
    assert not (tmp_path / "missing.db").exists()


@pytest.mark.postgres
def test_postgres_refuses_writes_even_after_reconnecting(pg_urls):
    with closing(PostgresStorage(pg_urls[1], "x", read_only=True)) as storage:
        for _ in range(2):
            with pytest.raises(StorageError, match="read-only"):
                storage.start_run("r", "paper", datetime(2026, 6, 16, tzinfo=UTC))
            assert storage.all_runs(5) is not None
            storage._db.close()
            storage.ensure_connected()


def test_the_page_gets_no_broker_or_ai_keys():
    env = {"PATH": "p", "SUPABASE_DB_URL": "db", "ALPACA_API_KEY": "a", "ALPACA_SECRET_KEY": "b",
           "TIINGO_API_TOKEN": "c", "OTHER": "d"}
    kept = dashboard_environment(env, {"SUPABASE_DB_URL", "ALPACA_API_KEY", "OTHER"})
    assert kept == {"PATH": "p", "SUPABASE_DB_URL": "db", "PYTHONUTF8": "1"}


def test_backtest_reports(tmp_path):
    (tmp_path / "develop-rotation.txt").write_text(
        "=== Backtest: develop period, x ===\n  PASS  first\n  FAIL  second\nOverall: FAIL\n")
    (tmp_path / "develop-rotation-trades.csv").write_text(
        "exited,qty,entry_price,net_return\n"
        "2016-01-07T15:00:00+00:00,2,10,-0.05\n2016-01-06T15:00:00+00:00,1,10,0.1\n")
    (report,) = data.backtest_reports(tmp_path)
    assert report.title == "Monthly sector rotation, prices from 2016 to 2021"
    assert report.passed is False and report.note
    assert report.marks == [(True, "first"), (False, "second")]
    assert [round(v, 6) for _, v in data.trade_curve(report.trades)] == [1.0, 0.0]


def test_the_page_renders(settings, monkeypatch, tmp_path):
    pytest.importorskip("streamlit")
    import yaml
    from streamlit.testing.v1 import AppTest

    from conftest import TEST_CONFIG
    from trading_bot.main import main

    raw = yaml.safe_load(TEST_CONFIG.read_text(encoding="utf-8"))
    raw["storage"] |= {"backend": "sqlite", "sqlite_path": str(tmp_path / "page.db"),
                       "kill_switch_path": str(tmp_path / "KILL")}
    config = tmp_path / "settings.yaml"
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setattr("sys.argv", [APP, str(config), "sqlite"])

    monkeypatch.setattr(data, "RESEARCH", tmp_path)
    monkeypatch.setattr(data, "SCANNER", tmp_path / "scans")
    (tmp_path / "scans").mkdir()
    stock = {"symbol": "ZZZ", "name": "Zed", "price": 20.5, "dollars": 2e9, "atr": 0.03, "live": 1.0,
             "spread_bps": 2.0, "together_with": 1, "status": "added", "reason": ""}
    (tmp_path / "scans" / "2027-01-01.json").write_text(json.dumps({
        "last_session": "2026-12-31", "funnel": [["All", 9]], "stocks": [stock],
        "rejected": [stock | {"symbol": "BAD", "spread_bps": None, "reason": "no spread data"}],
    }), encoding="utf-8")
    folders = tmp_path / "v1", tmp_path / "v2"
    monkeypatch.setattr(data, "SHADOW", folders)
    for folder, trades in zip(folders, (3, 7)):
        folder.mkdir()
        (folder / "report.txt").write_text(f"report of {folder.name}", encoding="utf-8")
        (folder / "summary.json").write_text(json.dumps({
            "name": folder.name, "title": "t", "sessions": 1, "trades": trades, "needed": 250,
            "verdict": "Too early", "profit_base": -0.5, "average_base": -0.001}), encoding="utf-8")
    (tmp_path / "2026-12-30.json").write_text(json.dumps({
        "created_at": "2026-12-30T14:00:00+00:00", "provider": "ollama", "model": "m",
        "symbols": [{"symbol": "NVDA", "status": "ok", "tone": "mixed", "removed": 1,
                     "points": [{"text": "[click](http://bad) **fact**", "articles": ["9"]}],
                     "articles": [{"id": "9", "headline": "Title", "source": "feed",
                                   "published": "2026-12-30T13:00:00+00:00",
                                   "held_back": False}]}]}), encoding="utf-8")

    page = AppTest.from_file(APP, default_timeout=30).run()
    assert any("[click](http://bad) **fact**" in t.value for t in page.text)  # not Markdown
    assert not any("bad" in m.value for m in page.markdown)
    assert {"report of v1", "report of v2"} <= {c.value for c in page.code}
    assert any("ZZZ" in str(d.value.to_dict()) for d in page.dataframe)
    assert any("no spread data" in str(d.value.to_dict()) for d in page.dataframe)
    assert any("7 of 250" in str(d.value.to_dict()) for d in page.dataframe)
    assert not page.exception and "no local database" in page.error[0].value

    assert main(["--config", str(config), "simulate"]) == 0
    page = AppTest.from_file(APP, default_timeout=30).run()
    assert not page.exception and not page.error
    assert page.metric[0].value == "$200.00"
    page.sidebar.radio[0].set_value("Simulated run").run()
    assert not page.exception and not page.error
    assert page.title[0].value == "Simulated run" and page.metric[0].value != "$200.00"

    # The only button writes AI notes. It is off without a provider.
    (button,) = page.button
    assert button.label == "Run research" and button.disabled
    raw["research"] |= {"provider": "ollama", "model": "m"}
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    ran = []
    monkeypatch.setattr(actions, "run_research", lambda c: ran.append(c) or (True, "Cost: $0"))
    page = AppTest.from_file(APP, default_timeout=30).run()
    assert not ran  # opening the page never starts it
    page.button[0].click().run()
    assert ran == [config] and not page.exception
    assert "Cost: $0" in [t.value for t in page.text]
    page.run()
    assert len(ran) == 1  # refreshing does not repeat it


def test_the_research_button_starts_one_fixed_command(monkeypatch, tmp_path):
    seen = []

    def run(command, **options):
        seen.append((command, options))
        return subprocess.CompletedProcess(command, code, "notes\nCost: $0.01\n", error)

    monkeypatch.setattr(actions.subprocess, "run", run)
    code, error = 0, ""
    assert actions.run_research(tmp_path / "s.yaml") == (True, "Cost: $0.01")
    command, options = seen[0]
    assert command[1:4] == ["-m", "trading_bot", "--config"] and command[5:] == ["research"]
    assert "env" not in options and not options.get("shell")
    code, error = 2, "Cannot start: no key"
    assert actions.run_research(tmp_path) == (False, "Cannot start: no key")
    code, error = 1, "Traceback secret"
    assert "secret" not in actions.run_research(tmp_path)[1]


def test_the_research_button_reports_a_real_refusal():
    from conftest import TEST_CONFIG

    worked, message = actions.run_research(TEST_CONFIG)  # its provider is none
    assert not worked and "provider is none" in message
