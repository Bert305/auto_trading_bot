import sqlite3
from contextlib import closing

import pytest
import yaml

from trading_bot import main as cli
from trading_bot.config import DEFAULT_CONFIG


@pytest.fixture
def config(tmp_path):
    raw = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    raw["storage"]["backend"] = "sqlite"
    raw["storage"]["sqlite_path"] = str(tmp_path / "bot.db")
    raw["storage"]["kill_switch_path"] = str(tmp_path / "KILL")
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return ["--config", str(path)]


def report(capsys):
    return capsys.readouterr().out.split("=== Session report")[1]


def test_simulation_is_deterministic_across_runs(config, capsys):
    assert cli.main([*config, "simulate"]) == 0
    first = report(capsys)
    assert cli.main([*config, "simulate"]) == 0
    assert report(capsys) == first
    assert "DAILY_LOSS_LOCK" in first and "ENTRY_REFUSED DEMO3" in first


def test_overnight_on_an_early_close_day(config, capsys):
    args = [*config, "simulate", "--scenario", "overnight", "--date", "2026-11-27"]
    assert cli.main(args) == 0
    text = report(capsys)
    assert "13:00 CRITICAL OPEN_UNPROTECTED DEMO1" in text


def test_holiday_exits_cleanly(config, capsys):
    assert cli.main([*config, "simulate", "--date", "2026-12-25"]) == 0
    assert "closed" in capsys.readouterr().out


def test_kill_switch_command_blocks_simulated_entries(config, capsys):
    cli.main([*config, "kill-switch", "on"])
    cli.main([*config, "simulate"])
    assert "Orders:\n  none" in report(capsys)
    cli.main([*config, "kill-switch", "off"])
    assert "off" in capsys.readouterr().out


def test_ctrl_c_shuts_down_with_a_report(config, capsys, monkeypatch, tmp_path):
    def interrupt(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.TradingEngine, "step", interrupt)
    assert cli.main([*config, "simulate"]) == 130
    assert report(capsys)
    with closing(sqlite3.connect(tmp_path / "bot.db")) as db:
        assert db.execute("SELECT status FROM strategy_runs").fetchall() == [("INTERRUPTED",)]


def test_missing_supabase_url_stops_instead_of_using_sqlite(config, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "load_dotenv", lambda path: None)
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    assert cli.main([*config, "--storage", "supabase", "simulate"]) == 2
    assert "SUPABASE_DB_URL is not set" in capsys.readouterr().err
    assert not (tmp_path / "bot.db").exists()


def test_unreachable_database_fails_cleanly_without_leaking(config, capsys, monkeypatch):
    monkeypatch.setattr(cli, "load_dotenv", lambda path: None)
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://bot:hunter2@127.0.0.1:1/postgres")
    assert cli.main([*config, "--storage", "supabase", "db-check"]) == 3
    output = capsys.readouterr()
    assert "cannot connect" in output.err and "hunter2" not in output.err + output.out


@pytest.mark.postgres
def test_simulation_on_postgres_matches_sqlite(config, capsys, monkeypatch, pg_urls):
    monkeypatch.setattr(cli, "load_dotenv", lambda path: None)
    monkeypatch.setenv("SUPABASE_DB_URL", pg_urls[1])
    assert cli.main([*config, "--storage", "supabase", "db-check"]) == 0
    assert "FAIL" not in capsys.readouterr().out
    assert cli.main([*config, "--storage", "supabase", "simulate"]) == 0
    postgres = report(capsys)
    assert cli.main([*config, "simulate"]) == 0
    assert postgres == report(capsys)
