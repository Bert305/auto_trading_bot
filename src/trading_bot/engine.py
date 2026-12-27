"""One trading session: reconcile, value, protect, exit, then consider entries."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from . import risk
from .broker import Broker, BrokerError, OrderRejected
from .config import Settings
from .market_data import DataCheck, MarketData, check_bars
from .models import ZERO, Action, Bar, Order, OrderStatus, OrderType, Side, Signal
from .portfolio import Ledger
from .reconciliation import ReconcileResult, reconcile
from .scheduler import ET, Calendar, Clock, Phase, Session, SessionPlan, settlement_date
from .storage import (
    DailyRecord,
    DuplicateOrderError,
    RiskEvent,
    Storage,
    StorageUnavailable,
)
from .strategy import PositionView, evaluate

log = logging.getLogger(__name__)

MAX_STORAGE_FAILURES = 3  # consecutive steps without a database before stopping


class TradingEngine:
    def __init__(
        self,
        settings: Settings,
        session: Session,
        clock: Clock,
        calendar: Calendar,
        data: MarketData,
        broker: Broker,
        storage: Storage,
        strategy_id: str,
        run_id: str,
    ) -> None:
        self.settings = settings
        self.plan = SessionPlan.build(session, settings.risk.no_entry_last_minutes)
        self.clock = clock
        self.data = data
        self.broker = broker
        self.storage = storage
        self.run_id = run_id
        self.interval = timedelta(minutes=settings.strategy.bar_minutes)
        self.order_prefix = f"tb-{_digest(strategy_id, 8)}-"
        self.marks: dict[str, Decimal] = {}
        self.calendar = calendar
        self.ledger = self._new_ledger()
        self._storage_failures = 0
        self._active_alerts: set[tuple[str, str | None]] = set()
        self._last_step: datetime | None = None
        self.daily: DailyRecord

    # --- lifecycle ---------------------------------------------------------
    def startup(self) -> None:
        """Rebuild state from storage, then reconcile before anything else."""
        now = self.clock.now()
        self.storage.start_run(self.run_id, self.settings.mode, now)
        self._rebuild_ledger()

        day = self.plan.session.date
        existing = self.storage.get_daily(day)
        if existing is None:
            # Baseline is the previous session's closing equity, so overnight
            # gaps count toward today's loss threshold.
            previous = self.storage.previous_daily(day)
            equity = (
                previous.ending_equity if previous else self.settings.risk.initial_allocation
            )
            existing = DailyRecord(day, equity, equity, ZERO, ZERO, False)
            self.storage.save_daily(existing, now)
        self.daily = existing
        self._reconcile(now)
        self._say(now, f"started; baseline equity ${self.daily.baseline_equity:.2f}")

    def _new_ledger(self) -> Ledger:
        risk_cfg = self.settings.risk
        return Ledger(
            risk_cfg.initial_allocation,
            lambda day: settlement_date(self.calendar, day, risk_cfg.settlement_days),
        )

    def _rebuild_ledger(self) -> None:
        ledger = self._new_ledger()
        for fill in self.storage.fills():
            ledger.apply_fill(fill)
        for symbol, position in ledger.positions.items():
            saved = self.storage.last_peak(symbol, position.opened_at) or ZERO
            known = self.ledger.positions.get(symbol)
            if known and known.opened_at == position.opened_at:
                saved = max(saved, known.peak_price)
            position.peak_price = max(position.peak_price, saved)
        self.ledger = ledger

    def step(self) -> None:
        """Run once per completed bar.

        Without the database nothing can be recorded, so no order is sent. The
        step is abandoned and the next one starts from freshly loaded state.
        """
        now = self.clock.now()
        try:
            self.storage.ensure_connected()
            if self._storage_failures:
                # A commit may have succeeded although its reply was lost.
                self._rebuild_ledger()
            self._step(now)
        except StorageUnavailable as exc:
            self._storage_failures += 1
            self._say(now, f"DATABASE UNAVAILABLE, no orders sent and client-side exits are NOT "
                      f"running: {exc}", logging.ERROR)
            if self._storage_failures >= MAX_STORAGE_FAILURES:
                raise
            return
        if self._storage_failures:
            self._event(now, "DATABASE_OUTAGE", "CRITICAL", None,
                        f"recovered after {self._storage_failures} abandoned step(s)")
            self._storage_failures = 0

    def _step(self, now: datetime) -> None:
        phase = self.plan.phase_at(now)
        if self._last_step and now - self._last_step > 2 * self.interval:
            self._event(now, "LOOP_GAP", "WARNING", None,
                        f"no activity for {now - self._last_step}; missed signals are not replayed")
        self._last_step = now

        recon = self._reconcile(now)
        if phase in (Phase.BEFORE_STARTUP, Phase.RESEARCH, Phase.FINISHED):
            return

        symbols = list(dict.fromkeys([*self.settings.watchlist, *self.ledger.positions]))
        bars, checks = self._load(symbols, now)
        self._update_positions(bars, checks)
        priced = all(checks[s].exit_problem is None for s in self.ledger.positions)
        self._update_daily(now, priced)

        killed = self.settings.storage.kill_switch_path.exists()
        self._alert(now, "KILL_SWITCH", "CRITICAL", None,
                    "entries blocked; protective exits stay active" if killed else None)
        if phase in (Phase.TRADING, Phase.EXIT_ONLY):
            self._cancel_entries(now, everything=killed or self.daily.loss_locked)
            self._handle_exits(now, bars, checks, recon)
            self._handle_entries(now, phase, bars, checks, recon, killed, priced)

        with self.storage.transaction():
            for symbol, position in self.ledger.positions.items():
                if symbol in self.marks:
                    self.storage.save_snapshot(self.run_id, position, self.marks[symbol], now)

    def shutdown(self, status: str) -> None:
        """Never liquidates. Leaves positions open and reports them.

        Working entries are cancelled because nothing would guard their fills.
        """
        now = self.clock.now()
        self.storage.ensure_connected()
        self._cancel_entries(now, everything=True)
        self._reconcile(now)
        for symbol, position in self.ledger.positions.items():
            if symbol not in self.broker.protected_symbols():
                self._event(now, "OPEN_UNPROTECTED", "CRITICAL", symbol,
                            f"{position.qty} shares remain open with no broker-held protection")
        self.storage.finish_run(self.run_id, status, now)
        self._say(now, f"stopped: {status}")

    # --- state updates -----------------------------------------------------
    def _reconcile(self, now: datetime) -> ReconcileResult:
        result = reconcile(self.broker, self.storage, self.ledger, self.order_prefix, now)
        for fill in result.new_fills:
            self._say(now, f"FILL  {fill.side} {fill.qty} {fill.symbol} @ {fill.price}")
        self._alert(now, "RECONCILIATION", "CRITICAL", None, "; ".join(result.issues) or None)
        return result

    def _load(
        self, symbols: list[str], now: datetime
    ) -> tuple[dict[str, list[Bar]], dict[str, DataCheck]]:
        max_age = timedelta(seconds=self.settings.risk.max_bar_age_seconds)
        bars, checks = {}, {}
        for symbol in symbols:
            bars[symbol] = self.data.get_bars(symbol, now)
            check = check_bars(
                bars[symbol], now, self.interval, max_age, self.settings.strategy.lookback_bars
            )
            checks[symbol] = check
            held = symbol in self.ledger.positions
            problem = check.exit_problem or check.entry_problem
            if problem and check.exit_problem and held:
                problem += " (client-side exits CANNOT be evaluated)"
            self._alert(now, "BAD_DATA", "CRITICAL" if held else "WARNING", symbol, problem)
            if self.settings.storage.store_market_bars and not check.exit_problem:
                self.storage.save_bars(self.run_id, bars[symbol])
        return bars, checks

    def _update_positions(
        self, bars: dict[str, list[Bar]], checks: dict[str, DataCheck]
    ) -> None:
        for symbol, position in self.ledger.positions.items():
            if checks[symbol].exit_problem:
                continue
            self.marks[symbol] = bars[symbol][-1].close
            # Only bars that began after entry, so pre-entry highs never count.
            highs = [b.high for b in bars[symbol] if b.start >= position.opened_at]
            position.peak_price = max([position.peak_price, *highs])

    def _update_daily(self, now: datetime, priced: bool) -> None:
        if not priced:
            return  # keep the last trustworthy valuation
        equity = self.ledger.equity(self.marks)
        hit = risk.loss_threshold_hit(equity, self.daily.baseline_equity, self.settings.risk)
        newly_locked = hit and not self.daily.loss_locked
        # Set in memory first: a failed save must never leave entries unlocked.
        self.daily = replace(
            self.daily,
            ending_equity=equity,
            realized_pnl=self.ledger.realized_by_date.get(self.plan.session.date, ZERO),
            unrealized_pnl=self.ledger.unrealized(self.marks),
            loss_locked=self.daily.loss_locked or hit,
        )
        with self.storage.transaction():
            self.storage.save_daily(self.daily, now)
            if newly_locked:
                self._event(now, "DAILY_LOSS_LOCK", "CRITICAL", None,
                            f"strategy P&L ${equity - self.daily.baseline_equity:.2f}; "
                            "new entries blocked for the rest of the session")

    # --- orders ------------------------------------------------------------
    def _working(self, side: Side | None = None, symbol: str | None = None) -> list[Order]:
        return [
            o for o in self.storage.orders()
            if not o.status.is_terminal
            and (side is None or o.side is side)
            and (symbol is None or o.symbol == symbol)
        ]

    def _cancel_entries(
        self, now: datetime, everything: bool = False, symbol: str | None = None
    ) -> None:
        """Cancel working BUY orders only. Exits are never cancelled here."""
        ttl = timedelta(minutes=self.settings.risk.entry_order_ttl_minutes)
        for order in self._working(Side.BUY, symbol):
            if not everything and now - order.created_at < ttl:
                continue
            if order.status not in (OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED):
                continue  # ambiguous: reconciliation must resolve it first
            try:
                self.broker.cancel_order(order.client_order_id)
                self._say(now, f"CANCEL requested for entry {order.symbol}")
            except BrokerError as exc:
                self._event(now, "CANCEL_FAILED", "CRITICAL", order.symbol, str(exc))

    def _handle_exits(
        self, now: datetime, bars: dict[str, list[Bar]], checks: dict[str, DataCheck],
        recon: ReconcileResult,
    ) -> None:
        for symbol in list(self.ledger.positions):
            if checks[symbol].exit_problem:
                continue
            position = self.ledger.positions[symbol]
            view = PositionView(position.avg_price, position.peak_price)
            signal = evaluate(bars[symbol], self.settings.strategy, view)
            if signal.action is not Action.EXIT_CANDIDATE:
                continue
            self.storage.save_signal(self.run_id, signal, now)
            if self._working(Side.BUY, symbol):
                # Finish the entry first; its last fills may change the size.
                self._cancel_entries(now, everything=True, symbol=symbol)
                recon = self._reconcile(now)
                position = self.ledger.positions[symbol]
            # Never sell more than the broker says is there: that would be a short.
            qty = min(position.qty, recon.broker_positions.get(symbol, ZERO))
            refused = risk.check_exit(
                market_open=True,
                broker_connected=recon.connected,
                working_orders=bool(self._working(symbol=symbol)),
                sellable_qty=qty,
            )
            if refused:
                self._event(now, "EXIT_DELAYED", "CRITICAL", symbol, "; ".join(refused))
                continue
            self._submit(now, signal, Side.SELL, qty, None)

    def _handle_entries(
        self, now: datetime, phase: Phase, bars: dict[str, list[Bar]],
        checks: dict[str, DataCheck], recon: ReconcileResult, killed: bool, priced: bool,
    ) -> None:
        today = self.plan.session.date
        for symbol in self.settings.watchlist:
            if symbol in self.ledger.positions or checks[symbol].exit_problem:
                continue
            signal = evaluate(bars[symbol], self.settings.strategy)
            if signal.action is not Action.BUY_CANDIDATE:
                continue
            self.storage.save_signal(self.run_id, signal, now)

            # Re-read for every symbol: an earlier entry this step uses budget.
            orders = self.storage.orders()
            working = [o for o in orders if not o.status.is_terminal]
            buys = [o for o in working if o.side is Side.BUY]
            ambiguous = [
                f"order {o.client_order_id} is unresolved"
                for o in working if o.status in (OrderStatus.UNKNOWN, OrderStatus.PENDING_SUBMIT)
            ]
            protected = self.broker.protected_symbols()
            ctx = risk.EntryContext(
                phase=phase,
                price=signal.price,
                kill_switch=killed,
                loss_locked=self.daily.loss_locked,
                data_problem=checks[symbol].entry_problem,
                unpriced_positions=not priced,
                blocking_issues=tuple(dict.fromkeys([*recon.issues, *ambiguous])),
                unprotected_overnight=tuple(
                    s for s, p in self.ledger.positions.items()
                    if p.opened_at.astimezone(ET).date() < today and s not in protected
                ),
                already_exposed=any(o.symbol == symbol for o in working),
                duplicate_signal=self.storage.get_order(self._order_id(signal, Side.BUY))
                is not None,
                open_exposures=len(self.ledger.positions.keys() | {o.symbol for o in buys}),
                # Everything except a definite "never placed" counts.
                entries_today=sum(
                    o.side is Side.BUY and o.session_date == today
                    and o.status not in (OrderStatus.REJECTED, OrderStatus.NOT_FOUND)
                    for o in orders
                ),
                settled_cash=self.ledger.settled_cash(today),
                reserved_cash=sum((o.remaining_qty * (o.limit_price or ZERO) for o in buys), ZERO),
            )
            decision = risk.check_entry(ctx, self.settings.risk)
            if decision.approved and not (
                self.broker.is_simulation or self.broker.can_protect(symbol, decision.qty)
            ):
                decision = risk.EntryDecision(("broker cannot protect this quantity",))
            if not decision.approved:
                self._event(now, "ENTRY_REFUSED", "WARNING", symbol, "; ".join(decision.reasons))
                continue
            self._submit(now, signal, Side.BUY, decision.qty, decision.limit_price)

    def _order_id(self, signal: Signal, side: Side) -> str:
        """Same symbol, side and bar always give the same ID, even after a restart."""
        return self.order_prefix + _digest(f"{signal.symbol}|{side}|{signal.bar_end}", 24)

    def _submit(
        self, now: datetime, signal: Signal, side: Side, qty: Decimal, limit: Decimal | None
    ) -> None:
        order = Order(
            client_order_id=self._order_id(signal, side),
            symbol=signal.symbol,
            side=side,
            order_type=OrderType.LIMIT if limit is not None else OrderType.MARKET,
            qty=qty,
            limit_price=limit,
            session_date=self.plan.session.date,
            created_at=now,
            reason=signal.reason,
        )
        try:
            self.storage.insert_order(self.run_id, order)  # saved BEFORE submission
        except DuplicateOrderError:
            self._event(now, "DUPLICATE_ORDER", "WARNING", signal.symbol,
                        "an order for this bar already exists; not resubmitted")
            return
        try:
            accepted = self.broker.submit_order(order)
        except OrderRejected as exc:
            self.storage.update_order(replace(order, status=OrderStatus.REJECTED), now)
            self._event(now, "ORDER_REJECTED", "WARNING", signal.symbol, str(exc))
        except BrokerError as exc:
            self.storage.update_order(replace(order, status=OrderStatus.UNKNOWN), now)
            self._event(now, "ORDER_AMBIGUOUS", "CRITICAL", signal.symbol,
                        f"{exc}; will reconcile, not retry")
        else:
            self.storage.update_order(
                replace(order, status=accepted.status, broker_order_id=accepted.broker_order_id),
                now,
            )
            price = f"limit {limit}" if limit is not None else "market"
            self._say(now, f"ORDER {side} {qty} {signal.symbol} {price} ({signal.reason})")

    # --- logging -----------------------------------------------------------
    def _alert(
        self, now: datetime, kind: str, severity: str, symbol: str | None, message: str | None
    ) -> None:
        """Record a continuing condition once when it starts, not every bar."""
        key = (kind, symbol)
        if message is None:
            self._active_alerts.discard(key)
        elif key not in self._active_alerts:
            self._active_alerts.add(key)
            self._event(now, kind, severity, symbol, message)

    def _event(
        self, now: datetime, kind: str, severity: str, symbol: str | None, message: str
    ) -> None:
        self.storage.save_event(self.run_id, RiskEvent(kind, severity, symbol, message, now))
        text = f"{kind} {symbol or ''} {message}".replace("  ", " ")
        self._say(now, text, logging.ERROR if severity == "CRITICAL" else logging.WARNING)

    @staticmethod
    def _say(now: datetime, text: str, level: int = logging.INFO) -> None:
        log.log(level, "[%s] %s", now.astimezone(ET).strftime("%m-%d %H:%M ET"), text)


def _digest(text: str, length: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:length]
