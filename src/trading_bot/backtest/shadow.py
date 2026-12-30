"""Shadow mode: the machine learning model practices on new days without trading.

Run after the close. For every finished session since it was switched on, the model
says what it would have bought, using only prices known at each moment and lessons
from earlier quarters. Guesses are recorded once and never changed. The bot does not
read any of this.
"""

from __future__ import annotations

import json
import shutil
import socket
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from statistics import fmean

import pandas as pd

from ..config import PROJECT_ROOT, ConfigError, Settings
from ..scheduler import Session
from . import history, learn, plan
from .compare import random_averages
from .history import CachedCalendar

FOLDER = PROJECT_ROOT / "data" / "shadow"
LOCK_PORT = 47655  # paper.py uses 47653, research.py 47654
SYMBOLS = tuple(dict.fromkeys(s for group in plan.GROUPS.values() for s in group))
DELAY = timedelta(minutes=20)  # free full-market prices arrive 15 minutes late
GIVE_UP = timedelta(days=4)  # then a day with missing prices is recorded as it is
TIMES = ["at", *(f"exited_{level}" for level in plan.SLIPPAGE_BPS)]
OUTCOME = [f"{name}_{level}" for level in plan.SLIPPAGE_BPS for name in ("entry", "net", "exited")]
RECORDED = ["symbol", "day", "at", "guess", *OUTCOME, "recorded_at"]

Download = Callable[[Sequence[str], date, date, Path], None]


def is_on(folder: Path = FOLDER) -> bool:
    return (folder / "state.json").exists()


def start(folder: Path = FOLDER, now: datetime | None = None) -> str:
    """Switch it on. Only sessions that open after this moment will ever count."""
    if is_on(folder):
        return "Shadow mode is already on."
    now = now or datetime.now(UTC)
    folder.mkdir(parents=True, exist_ok=True)
    state = folder / "state.partial"
    state.write_text(json.dumps({"started_at": now.isoformat()}), encoding="utf-8")
    state.replace(folder / "state.json")
    return "Shadow mode is on. It counts sessions that open from now on."


@contextmanager
def _only_one_run() -> Iterator[None]:
    with socket.socket() as lock:
        try:
            lock.bind(("127.0.0.1", LOCK_PORT))
        except OSError:
            raise ConfigError("shadow mode is already updating") from None
        yield


def update(
    settings: Settings, folder: Path = FOLDER, now: datetime | None = None,
    download: Download = history.download, workers: int = learn.WORKERS,
) -> str:
    """Record every new finished session, then report progress."""
    if not is_on(folder):
        raise ConfigError("shadow mode is off; run 'shadow start' first")
    with _only_one_run():
        now = now or datetime.now(UTC)
        started = datetime.fromisoformat(
            json.loads((folder / "state.json").read_text(encoding="utf-8"))["started_at"])
        _get_prices(folder, now, download)
        calendar = CachedCalendar.load(folder)
        sessions = [s for s in calendar.sessions if s.close + DELAY <= now]
        data = _examples(folder, sessions, calendar, settings, workers)
        done = read_guesses(folder)
        recorded = set(done["day"])
        new = [s for s in sessions if s.open > started and s.date not in recorded]
        ready = _ready(new, data, now)
        if ready:
            days = {s.date for s in ready}
            scored = learn.walk_forward(data, min(days), plan.LEARN_SETTINGS)
            scored = scored[scored["day"].isin(days)
                            & scored["symbol"].isin(plan.GROUPS[plan.LEARN_GROUP])]
            _record(folder, done, scored.assign(recorded_at=now.isoformat()))
        waiting = len(new) - len(ready)
        return report(settings, folder, waiting)


def _get_prices(folder: Path, now: datetime, download: Download) -> None:
    # Prices already saved for the backtest are copied, never moved or changed.
    for path in history.HISTORY.glob("*-20[0-9][0-9].csv.gz"):
        if path.name.split("-")[0] in SYMBOLS and not (folder / path.name).exists():
            shutil.copy2(path, folder / path.name)
    # A year that was still running when it was saved has to be fetched again.
    for symbol in SYMBOLS:
        for path in folder.glob(f"{symbol}-20[0-9][0-9].csv.gz"):
            year = int(path.name.split("-")[1][:4])
            if datetime.fromtimestamp(path.stat().st_mtime, UTC).year <= year:
                path.unlink()
    download(SYMBOLS, plan.PERIODS["develop"][0], (now - DELAY).date(), folder)


def _examples(
    folder: Path, sessions: list[Session], calendar: CachedCalendar, settings: Settings,
    workers: int,
) -> pd.DataFrame:
    """Examples for every year. Finished years are worked out once and kept."""
    last_session = {s.date.year: s.date for s in calendar.sessions}
    kept, jobs = [], []
    for year in sorted({s.date.year for s in sessions}):
        finished = sessions[-1].date >= last_session[year]
        for symbol in SYMBOLS:
            path = folder / f"examples-{symbol}-{year}.csv.gz"
            if path.exists():
                kept.append(_read(path))
            else:
                jobs.append((folder, symbol, year, sessions, settings, path if finished else None))
    if workers and len(jobs) > 1:
        with ProcessPoolExecutor(workers) as pool:
            made = list(pool.map(_year_examples, jobs))
    else:
        made = [_year_examples(job) for job in jobs]
    data = pd.concat([f for f in (*kept, *made) if len(f)], ignore_index=True)
    # Training depends slightly on row order, so always use the backtest's: by symbol, then time.
    return data.sort_values(["symbol", "at"], ignore_index=True, key=lambda c: (
        c.map(SYMBOLS.index) if c.name == "symbol" else c))


@lru_cache(maxsize=1)
def _load(symbol: str, first: date, last: date, folder: Path) -> history.SymbolHistory:
    return history.load(symbol, first, last, folder)


def _year_examples(job: tuple) -> pd.DataFrame:
    folder, symbol, year, sessions, settings, save_to = job
    first = next(i for i, s in enumerate(sessions) if s.date.year == year)
    used = [s for s in sessions[max(0, first - learn.WARMUP_DAYS):] if s.date.year <= year]
    span = used[0].date, used[-1].date
    # The newest daily close is not needed yet and may not have been published.
    closes = learn.load_closes(symbol, used[:-1], folder)
    frame = learn.examples(history.load(symbol, *span, folder),
                           _load(plan.BENCHMARK, *span, folder), closes, used, settings)
    if save_to:
        history._save(frame, save_to)
    return frame


def _read(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path)
    frame["day"] = [date.fromisoformat(d) for d in frame["day"]]
    for column in TIMES:
        frame[column] = pd.to_datetime(frame[column], utc=True, format="ISO8601")
    return frame


def _ready(new: list[Session], data: pd.DataFrame, now: datetime) -> list[Session]:
    """New sessions in order, stopping at one whose prices have not all arrived."""
    group = plan.GROUPS[plan.LEARN_GROUP]
    counts = data[data["symbol"].isin(group)].groupby("day").size()
    ready = []
    for session in new:
        slots = (session.close - session.open) // learn.SLOT - 1
        complete = counts.get(session.date, 0) >= slots * len(group)
        if not complete and now - session.close < GIVE_UP:
            break
        ready.append(session)
    return ready


def read_guesses(folder: Path = FOLDER) -> pd.DataFrame:
    path = folder / "guesses.csv.gz"
    return _read(path) if path.exists() else pd.DataFrame(columns=RECORDED)


def _record(folder: Path, done: pd.DataFrame, new: pd.DataFrame) -> None:
    both = pd.concat([done, new[RECORDED]], ignore_index=True) if len(done) else new[RECORDED]
    history._save(both, folder / "guesses.csv.gz")


def report(settings: Settings, folder: Path = FOLDER, waiting: int = 0) -> str:
    guesses = read_guesses(folder)
    lines = ["=== Machine learning shadow mode: practice only, no orders ==="]
    if waiting:
        lines.append(f"Waiting for complete prices for {waiting} session(s).")
    if guesses.empty:
        return _save_report(folder, [*lines, "No finished sessions recorded yet."])

    size, start_value = float(plan.LEARN_POSITION), float(settings.risk.initial_allocation)
    taken = {level: learn.choose(guesses, settings, level) for level in plan.SLIPPAGE_BPS}
    base = taken["base"]
    learn._write_trades(base, folder / "trades.csv")
    lines += [f"Sessions           : {guesses['day'].nunique()} "
              f"({min(guesses['day'])} to {max(guesses['day'])})",
              f"Trades it would have made: {len(base)} of the {plan.SHADOW_TRADES} needed to judge it"]
    profit = {}
    for level, trades in taken.items():
        net = trades[f"net_{level}"]
        profit[level] = size * float(net.sum())
        if len(net):
            lines.append(f"With {level} costs{'' if level == 'harsh' else ' '}   : "
                         f"${profit[level]:+.2f} on ${start_value:.0f}, {net.mean():+.3%} per "
                         f"trade, {(net > 0).mean():.0%} won")
    if len(base) < plan.SHADOW_TRADES:
        return _save_report(folder, [*lines, "Too early to judge: this can still be luck."])

    # Judged once, on the first SHADOW_TRADES trades, so waiting for a lucky day is impossible.
    judged = {level: trades.head(plan.SHADOW_TRADES) for level, trades in taken.items()}
    last_day = judged["base"]["day"].max()
    known = guesses[guesses["net_base"].notna() & (guesses["day"] <= last_day)]
    pools = {s: rows["net_base"].tolist() for s, rows in known.groupby("symbol")}
    averages = random_averages(pools, judged["base"]["symbol"].tolist(), plan.RANDOM_SETS, "shadow")
    beaten = 100 * sum(a < judged["base"]["net_base"].mean() for a in averages) / len(averages)
    marks = [("makes money after base costs", judged["base"]["net_base"].sum() > 0),
             ("makes money after harsh costs", judged["harsh"]["net_harsh"].sum() > 0),
             (f"beats {plan.RANDOM_PERCENTILE}% of random entry sets "
              f"({fmean(averages):+.3%} on average)", beaten >= plan.RANDOM_PERCENTILE)]
    lines += ["", f"--- Judged on the first {plan.SHADOW_TRADES} trades ---",
              *(f"  {'PASS' if ok else 'FAIL'}  {name}" for name, ok in marks),
              f"Overall: {'PASS' if all(ok for _, ok in marks) else 'FAIL'}"]
    return _save_report(folder, lines)


def _save_report(folder: Path, lines: list[str]) -> str:
    text = "\n".join(lines) + "\n"
    (folder / "report.txt").write_text(text, encoding="utf-8")
    return text
