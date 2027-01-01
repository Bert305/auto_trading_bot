"""Everything the dashboard shows, loaded and calculated without any UI code."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..backtest import plan
from ..config import PROJECT_ROOT, Settings
from ..models import ZERO, Fill, Order, Purpose, Side, Signal
from ..portfolio import Ledger
from ..postgres_storage import PostgresStorage, database_url_from_env
from ..scheduler import ET, StaticNyseCalendar, settlement_date
from ..storage import DailyRecord, RiskEvent, RunRecord, SQLiteStorage, SqlStorage

BACKTESTS = PROJECT_ROOT / "data" / "backtests"
RESEARCH = PROJECT_ROOT / "data" / "research"
SCANNER = PROJECT_ROOT / "data" / "scanner"
SHADOW = (PROJECT_ROOT / "data" / "shadow", PROJECT_ROOT / "data" / "shadow-v2")
ROW_LIMIT = 500
QUIET_AFTER = timedelta(minutes=15)  # the bot saves after every 5-minute bar

TESTS = {  # in display order; the first is what the bot trades
    "watchlist": "Dip-and-recovery, your watchlist",
    "sectors": "Dip-and-recovery, sector funds",
    "uptrend": "Dip-and-recovery in uptrends only, your watchlist",
    "learn": "Machine learning entries, your watchlist",
    "rotation": "Monthly sector rotation",
}

# Reports are kept as they were written, so known problems are shown beside them.
REPORT_NOTES = {
    "develop-rotation": "This run used Alpaca's dividend-adjusted prices, which leave out some "
    "payouts. On corrected prices it still failed, and did worse against random picks (50.9%). "
    "See README.md.",
}


@dataclass(frozen=True)
class PositionView:
    symbol: str
    qty: Decimal
    avg_price: Decimal
    mark: Decimal | None
    marked_at: datetime | None
    unrealized: Decimal | None
    opened_at: datetime
    protection: str
    protected: bool


@dataclass(frozen=True)
class ClosedTrade:
    symbol: str
    entered: datetime
    exited: datetime
    cost: Decimal
    proceeds: Decimal
    exit_reason: str

    @property
    def pnl(self) -> Decimal:
        return self.proceeds - self.cost


@dataclass(frozen=True)
class LedgerView:
    loaded_at: datetime
    start_value: Decimal
    cash: Decimal
    unsettled: Decimal
    positions: list[PositionView]
    realized: Decimal
    closed: list[ClosedTrade]
    fills: list[Fill]  # the rest are newest first, up to ROW_LIMIT; fills are complete
    orders: list[Order]
    signals: list[Signal]
    events: list[RiskEvent]
    runs: list[RunRecord]
    days: list[tuple[DailyRecord, datetime]]

    @property
    def unrealized(self) -> Decimal | None:
        """None if any open position has no saved price yet."""
        values = [p.unrealized for p in self.positions]
        return None if None in values else sum((v for v in values if v is not None), ZERO)

    @property
    def equity(self) -> Decimal | None:
        if self.unrealized is None:
            return None
        return self.start_value + self.realized + self.unrealized


def open_read_only(settings: Settings, strategy_id: str) -> SqlStorage:
    """The database refuses writes on this connection. Never falls back to the other one."""
    if settings.storage.backend == "supabase":
        return PostgresStorage(database_url_from_env(), strategy_id, read_only=True)
    return SQLiteStorage(settings.storage.sqlite_path, strategy_id, read_only=True)


def paper_ledger(settings: Settings) -> str:
    return f"{settings.strategy.id}:paper"


def simulated_runs(settings: Settings) -> list[RunRecord]:
    with closing(open_read_only(settings, "dashboard")) as storage:
        return [r for r in storage.all_runs(ROW_LIMIT) if ":sim:" in r.strategy_id]


def load_ledger(settings: Settings, strategy_id: str, now: datetime) -> LedgerView:
    """Opens a connection, reads, and closes it, so an idle page holds nothing open."""
    with closing(open_read_only(settings, strategy_id)) as storage:
        return _view(settings, storage, now)


def _view(settings: Settings, storage: SqlStorage, now: datetime) -> LedgerView:
    calendar, risk = StaticNyseCalendar(), settings.risk
    ledger = Ledger(risk.initial_allocation,
                    lambda day: settlement_date(calendar, day, risk.settlement_days))
    fills, orders = storage.fills(), storage.orders()
    for fill in fills:
        ledger.apply_fill(fill)

    session = calendar.session(now.astimezone(ET).date())
    market_open = session is not None and session.open <= now < session.close
    positions = []
    for symbol, p in ledger.positions.items():
        found = storage.last_mark(symbol, p.opened_at)
        mark, marked_at = found or (None, None)
        text, safe = _protection(symbol, p.qty, orders, market_open)
        positions.append(PositionView(
            symbol, p.qty, p.avg_price, mark, marked_at,
            None if mark is None else p.qty * mark - p.cost, p.opened_at, text, safe,
        ))
    return LedgerView(
        loaded_at=now,
        start_value=risk.initial_allocation,
        cash=ledger.cash,
        unsettled=ledger.unsettled_cash(now.astimezone(ET).date()),
        positions=positions,
        realized=sum(ledger.realized_by_date.values(), ZERO),
        closed=closed_trades(fills, orders),
        fills=fills,
        orders=orders[::-1][:ROW_LIMIT],
        signals=storage.recent_signals(ROW_LIMIT),
        events=storage.recent_events(ROW_LIMIT),
        runs=storage.ledger_runs(ROW_LIMIT),
        days=storage.daily_history(),
    )


def _protection(
    symbol: str, qty: Decimal, orders: Sequence[Order], market_open: bool
) -> tuple[str, bool]:
    if not market_open:
        return "None: day stops end at the close", False
    working = [o for o in orders
               if o.symbol == symbol and o.side is Side.SELL and not o.status.is_terminal]
    for o in working:
        if o.is_ambiguous:
            return "Unclear: waiting for the broker to confirm", False
        if o.purpose is Purpose.EXIT:
            return "Being sold now", True
        if o.remaining_qty == qty:
            return f"Broker-held stop at ${o.stop_price}", True
    return "NO WORKING STOP", False


def closed_trades(fills: Sequence[Fill], orders: Sequence[Order]) -> list[ClosedTrade]:
    """Newest first. A trade runs from the first purchase until nothing is left."""
    reasons = {o.client_order_id: o.reason for o in orders}
    open_: dict[str, tuple[datetime, Decimal, Decimal, Decimal]] = {}
    closed = []
    for f in fills:
        entered, held, cost, proceeds = open_.get(f.symbol, (f.filled_at, ZERO, ZERO, ZERO))
        if f.side is Side.BUY:
            open_[f.symbol] = (entered, held + f.qty, cost + f.qty * f.price, proceeds)
            continue
        held, proceeds = held - f.qty, proceeds + f.qty * f.price
        if held == 0:
            open_.pop(f.symbol, None)
            closed.append(ClosedTrade(f.symbol, entered, f.filled_at, cost, proceeds,
                                      reasons.get(f.client_order_id, "")))
        else:
            open_[f.symbol] = (entered, held, cost, proceeds)
    return closed[::-1]


def session_status(view: LedgerView, now: datetime) -> tuple[str, str]:
    """(level, text) for the newest run. Level is good, warning, critical or idle."""
    if not view.runs:
        return "idle", "No session yet"
    run = view.runs[0]
    started = run.started_at.astimezone(ET)
    if run.status != "RUNNING":
        level = {"COMPLETED": "good", "INTERRUPTED": "warning"}.get(run.status, "critical")
        return level, f"Last session {run.status.lower()} ({started:%b %d, %Y})"
    session = StaticNyseCalendar().session(started.date())
    if session is None or now >= session.close + timedelta(minutes=30):
        return "critical", f"The {started:%b %d, %Y} session stopped without closing properly"
    seen = max([run.started_at, *(updated for _, updated in view.days)])
    if now < session.open + QUIET_AFTER or now >= session.close or now - seen <= QUIET_AFTER:
        return "good", f"Running since {started:%H:%M} ET"
    minutes = int((now - seen).total_seconds() // 60)
    return "critical", f"No update for {minutes} minutes. Check the bot's terminal"


@dataclass(frozen=True)
class CostEstimate:
    sales: int
    traded: Decimal
    fees: Decimal
    slippage: Decimal


def estimate_costs(fills: Sequence[Fill]) -> CostEstimate:
    """What the paper trades might have cost for real, with the backtest's assumptions."""
    sales = len({f.client_order_id for f in fills if f.side is Side.SELL})
    traded = sum((f.qty * f.price for f in fills), ZERO)
    return CostEstimate(sales, traded, sales * plan.FEES_PER_SALE,
                        traded * plan.SLIPPAGE_BPS["base"] / 10_000)


@dataclass(frozen=True)
class BacktestReport:
    name: str
    title: str
    passed: bool | None
    marks: list[tuple[bool, str]]
    text: str
    note: str | None
    trades: Path | None


def backtest_reports(folder: Path = BACKTESTS) -> list[BacktestReport]:
    reports = []
    order = list(TESTS)
    for path in sorted(folder.glob("*.txt"), key=lambda p: (
        order.index(p.stem.split("-")[-1]) if p.stem.split("-")[-1] in order else len(order),
        p.stem,
    )):
        text = path.read_text(encoding="utf-8")
        overall = re.search(r"^Overall: (PASS|FAIL)$", text, re.MULTILINE)
        marks = re.findall(r"^  (PASS|FAIL)  (.+)$", text, re.MULTILINE)
        trades = path.with_name(f"{path.stem}-trades.csv")
        reports.append(BacktestReport(
            path.stem, _title(path.stem),
            overall[1] == "PASS" if overall else None,
            [(result == "PASS", name) for result, name in marks],
            text, REPORT_NOTES.get(path.stem), trades if trades.exists() else None,
        ))
    return reports


def _title(stem: str) -> str:
    period, _, test = stem.partition("-")
    # Rotation needs a year of prices first, so its trades start after these dates.
    dates = {**plan.PERIODS, "earlier": plan.EARLIER}.get(period)
    if dates is None or test not in TESTS:
        return stem
    return f"{TESTS[test]}, prices from {dates[0].year} to {dates[1].year}"


def latest_json(folder: Path) -> dict[str, Any] | None:
    """The newest dated file, or None. AI notes are untrusted: show them as plain text."""
    files = sorted(folder.glob("????-??-??.json"))
    if not files:
        return None
    try:
        report: dict[str, Any] = json.loads(files[-1].read_text(encoding="utf-8"))
        return report
    except (OSError, ValueError):
        return None


def shadow_report(folder: Path) -> tuple[dict[str, Any], str, list[dict[str, str]]] | None:
    """An ML trial's summary, report and trades, newest first. None if it has none yet."""
    try:
        text = (folder / "report.txt").read_text(encoding="utf-8")
        summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    path = folder / "trades.csv"
    if not path.exists():
        return summary, text, []
    with path.open(encoding="utf-8", newline="") as file:
        return summary, text, list(csv.DictReader(file))[::-1][:ROW_LIMIT]


def trade_curve(path: Path) -> list[tuple[datetime, float]]:
    """Running profit after each trade in a saved backtest, at base costs."""
    total, curve = 0.0, []
    with path.open(encoding="utf-8", newline="") as file:
        rows = sorted(csv.DictReader(file), key=lambda r: r["exited"])
    for r in rows:
        total += float(r["qty"]) * float(r["entry_price"]) * float(r["net_return"])
        curve.append((datetime.fromisoformat(r["exited"]), total))
    return curve
