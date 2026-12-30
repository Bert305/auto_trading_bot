"""Shadow mode, on invented prices. No network."""

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pandas as pd
import pytest
from test_backtest import ALL, wild_history

from trading_bot import main as cli
from trading_bot.backtest import history, learn, plan, shadow
from trading_bot.config import ConfigError
from trading_bot.scheduler import SimulatedClock

pytest.importorskip("sklearn")
START = 28  # index of the first session that counts; June sessions are only lessons
SESSIONS = ALL[:40]


def trial(folder, name="v1", percentile=95):
    return shadow.Trial(name, "test", folder, ("X", "SPY"), ("X", "SPY"), percentile)


@pytest.fixture
def market(tmp_path, monkeypatch):
    """A fake price service that only knows sessions finished by `now`."""
    monkeypatch.setattr(learn, "WARMUP_DAYS", 5)
    monkeypatch.setattr(shadow, "LOCK_PORT", 0)  # any free port, so a real update cannot clash
    monkeypatch.setattr(plan, "LEARN_SETTINGS", plan.LEARN_SETTINGS | {"min_samples_leaf": 5})
    monkeypatch.setattr(shadow, "V1", trial(tmp_path / "no-v1"))
    monkeypatch.setattr(history, "HISTORY", tmp_path / "none")
    days = {s: wild_history(s, s, SESSIONS).days for s in ("X", "SPY")}
    monkeypatch.setattr(learn, "features", _short_features(learn.features))

    def download_until(last_index, missing=()):
        def download(symbols, first, last, folder):
            (folder / "calendar.json").write_text(json.dumps(
                [[s.date.isoformat(), s.open.isoformat(), s.close.isoformat()] for s in ALL]))
            for symbol in symbols:
                kept = {d: b for d, b in days[symbol].items()
                        if d <= SESSIONS[last_index].date and (symbol, d) not in missing}
                history._save(pd.DataFrame(
                    [(b.start.isoformat(), b.open, b.high, b.low, b.close, b.volume)
                     for rows in kept.values() for b in rows],
                    columns=["start", *history.PRICE_COLUMNS, "volume"]),
                    history._path(folder, symbol, 2026))
                closes = [float(days[symbol][s.date][-1].close) for s in SESSIONS[:last_index]]
                history._save(pd.DataFrame({
                    "date": [s.date.isoformat() for s in SESSIONS[:last_index]],
                    "raw": closes, "split": closes, "total": closes}),
                    history._daily_path(folder, symbol))
        return download

    return download_until


def _short_features(real):
    # Fewer warm-up days than the real 50, so repeat the first close.
    return lambda today, yesterday, closes, spy: real(
        today, yesterday, [closes[0]] * 50 + list(closes), spy)


def after(index):
    return SESSIONS[index].close + timedelta(minutes=30)


def test_only_new_sessions_count_and_records_never_change(settings, market, tmp_path):
    folder = tmp_path / "shadow"
    with pytest.raises(ConfigError, match="off"):
        shadow.update(settings, trial(folder), after(START), market(START), 0)
    shadow.start(trial(folder), SESSIONS[START].open - timedelta(hours=1))
    text = shadow.update(settings, trial(folder), after(START), market(START), 0)
    first = shadow.read_guesses(folder)
    assert set(first["day"]) == {SESSIONS[START].date}
    assert "Too early to judge" in text or "0 of the" in text

    # Two sessions later it catches up on both and leaves the first alone.
    shadow.update(settings, trial(folder), after(START + 2), market(START + 2), 0)
    later = shadow.read_guesses(folder)
    assert set(later["day"]) == {s.date for s in SESSIONS[START:START + 3]}
    pd.testing.assert_frame_equal(later.head(len(first)), first)
    shadow.update(settings, trial(folder), after(START + 2), market(START + 2), 0)
    assert len(shadow.read_guesses(folder)) == len(later)


def test_starting_during_a_session_skips_that_session(settings, market, tmp_path):
    shadow.start(trial(tmp_path / "s"), SESSIONS[START].open + timedelta(minutes=1))
    text = shadow.update(settings, trial(tmp_path / "s"), after(START), market(START), 0)
    assert "No finished sessions" in text


def test_catching_up_gives_the_same_guesses_as_daily_updates(settings, market, tmp_path):
    daily, once = tmp_path / "a", tmp_path / "b"
    for folder in (daily, once):
        shadow.start(trial(folder), SESSIONS[START].open - timedelta(hours=1))
    for i in range(START, START + 3):
        shadow.update(settings, trial(daily), after(i), market(i), 0)
    shadow.update(settings, trial(once), after(START + 2), market(START + 2), 0)
    columns = [c for c in shadow.RECORDED if c != "recorded_at"]
    pd.testing.assert_frame_equal(
        shadow.read_guesses(daily)[columns].sort_values(["at", "symbol"], ignore_index=True),
        shadow.read_guesses(once)[columns].sort_values(["at", "symbol"], ignore_index=True))


def test_missing_prices_are_waited_for_and_then_given_up_on(settings, market, tmp_path):
    folder, hole = tmp_path / "s", {("X", SESSIONS[START].date)}
    shadow.start(trial(folder), SESSIONS[START].open - timedelta(hours=1))
    text = shadow.update(settings, trial(folder), after(START), market(START, hole), 0)
    assert "Waiting" in text and shadow.read_guesses(folder).empty
    late = START + 5
    shadow.update(settings, trial(folder), after(late), market(late, hole), 0)
    assert SESSIONS[START].date in set(shadow.read_guesses(folder)["day"])


def test_saved_backtest_prices_are_copied_not_changed(settings, market, tmp_path, monkeypatch):
    old = tmp_path / "old"
    old.mkdir()
    (old / "X-2020.csv.gz").write_bytes(b"saved")
    monkeypatch.setattr(history, "HISTORY", old)
    folder = tmp_path / "s"
    folder.mkdir()
    shadow._get_prices(replace(trial(folder), learns_from=("X",)), after(START), lambda *a: None)
    assert (old / "X-2020.csv.gz").read_bytes() == b"saved"
    assert (folder / "X-2020.csv.gz").exists()


def test_it_is_judged_once_on_the_first_trades(settings, tmp_path, monkeypatch):
    monkeypatch.setattr(plan, "SHADOW_TRADES", 20)
    rows = []
    for n, session in enumerate(ALL[:30]):
        for slot, net in ((1, 0.01), (2, -0.01)):
            at = pd.Timestamp(session.open) + slot * learn.SLOT
            net = net if n < 20 else -0.5  # terrible, but after the judged trades
            row = {"symbol": "X", "day": session.date, "at": at, "recorded_at": "",
                   "guess": 0.01 if slot == 1 else -0.01}
            for level in plan.SLIPPAGE_BPS:
                row |= {f"entry_{level}": 100.0, f"net_{level}": net,
                        f"exited_{level}": at + learn.SLOT / 2}
            rows.append(row)
    frame = pd.DataFrame(rows)[shadow.RECORDED]
    history._save(frame[frame["day"] <= ALL[18].date], tmp_path / "guesses.csv.gz")
    assert "Too early" in shadow.report(settings, trial(tmp_path))
    history._save(frame, tmp_path / "guesses.csv.gz")
    assert "Overall: PASS" in shadow.report(settings, trial(tmp_path))


@pytest.mark.parametrize("minutes, waits", [(1, 20 * 60), (30, None), (-60, None)])
def test_it_waits_for_the_days_last_prices(settings, monkeypatch, minutes, waits):
    now, done = ALL[0].close + timedelta(minutes=minutes), []
    monkeypatch.setattr(cli, "SystemClock", lambda: SimulatedClock(now))
    monkeypatch.setattr(cli.time, "sleep", lambda s: done.append(s))
    monkeypatch.setattr(shadow, "is_on", lambda t: True)
    monkeypatch.setattr(shadow, "update_all", lambda s: done.append("updated") or "")
    cli.practice_after_session(settings)
    assert done == ([waits] if waits else []) + ["updated"]  # stopped early: no hours of waiting


def test_a_practice_problem_never_spoils_a_session(settings, monkeypatch, capsys):
    late = SimulatedClock(ALL[0].close + timedelta(hours=1))  # so it never really waits
    monkeypatch.setattr(cli, "SystemClock", lambda: late)
    monkeypatch.setattr(shadow, "is_on", lambda t: True)
    monkeypatch.setattr(shadow, "update_all", lambda s: 1 / 0)
    cli.practice_after_session(settings)
    assert "session itself is fine" in capsys.readouterr().out


def test_v1_never_changes():
    """These values define a running trial. If this fails, add a new trial instead."""
    v1, v2 = shadow.TRIALS
    five = ("SPY", "QQQ", "NVDA", "TSLA", "AMD")
    funds = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
    assert (v1.trades, v1.learns_from, v1.percentile) == (five, five + funds, 95)
    new = ("AAPL", "AMZN", "META", "MSFT", "IWM")
    assert (v2.trades, v2.learns_from, v2.percentile) == (five + new, five + funds + new, 97.5)
    assert v1.folder.name == "shadow" and v2.folder.name == "shadow-v2"
    assert plan.SHADOW_TRADES == 250 and plan.LEARN_POSITION == 50 and len(learn.FEATURES) == 19
    assert plan.LEARN_SETTINGS == {
        "max_iter": 200, "learning_rate": 0.05, "max_depth": 3, "min_samples_leaf": 500,
        "l2_regularization": 10.0, "early_stopping": False, "random_state": 0}
    assert plan.SLIPPAGE_BPS == {"base": 5, "harsh": 15} and plan.FEES_PER_SALE == D("0.02")
    assert plan.LEARN_FIRST_TRADE == date(2018, 1, 1)


def test_changing_the_bots_settings_does_not_change_a_trial(settings):
    changed = replace(
        settings, strategy=replace(settings.strategy, stop_loss_pct=D("0.09"), dip_pct=D("0.01")),
        risk=replace(settings.risk, max_open_positions=9, max_entries_per_day=9,
                     entry_order_ttl_minutes=1, flatten_minutes_before_close=30))
    fixed = shadow.fixed_rules(changed)
    assert fixed.strategy.stop_loss_pct == D("0.02") and fixed.risk == shadow.fixed_rules(
        settings).risk


def test_trials_are_separate_and_one_failure_does_not_stop_the_other(
    settings, market, tmp_path, monkeypatch
):
    one, two = trial(tmp_path / "1"), trial(tmp_path / "2", "v2", 97.5)
    monkeypatch.setattr(shadow, "TRIALS", (one, two))
    for t in (one, two):
        shadow.start(t, SESSIONS[START].open - timedelta(hours=1))
    shadow.update(settings, one, after(START), market(START), 0)
    before = {p.name: p.read_bytes() for p in one.folder.iterdir()}
    monkeypatch.setattr(shadow, "V1", one)
    shadow.update(settings, two, after(START + 1), market(START + 1), 0)
    assert before == {p.name: p.read_bytes() for p in one.folder.iterdir()}
    assert len(shadow.read_guesses(two.folder)) > len(shadow.read_guesses(one.folder)) > 0

    def update(s, t):
        if t is one:
            raise OSError("secret detail")
        return "v2 is fine"

    monkeypatch.setattr(shadow, "update", update)
    text = shadow.update_all(settings)
    assert "v1 was not updated (OSError)" in text and "v2 is fine" in text
    assert "secret" not in text
