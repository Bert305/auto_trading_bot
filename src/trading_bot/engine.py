"""One trading session: reconcile, value, exit or protect, then consider entries.

`step` runs once per completed bar and does everything. `tick` runs every few
seconds in between and only looks after orders, protective stops and exits.

Each open position is always in one of two situations: covered by a protective
stop held at the broker, or being sold. Only one sell order may exist at a time,
so switching between them means cancelling, waiting for the broker to confirm,
and only then placing the next order.
"""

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
from .models import (
    ZERO,
    Action,
    Bar,
    Order,
    OrderStatus,
    OrderType,
    Purpose,
    Side,
    Signal,
)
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

OUTAGE_REMINDER = timedelta(minutes=5)  # how often a continuing outage is logged
EXIT_RETRY_DELAY = timedelta(seconds=60)  # after the broker refuses a sale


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
        max_gap: timedelta | None = None,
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
        self.accepting_entries = True
        self._max_gap = max_gap or 2 * self.interval
        self._flatten_at = session.close - timedelta(
            minutes=settings.risk.flatten_minutes_before_close
        )
        self._exits: dict[str, str] = {}  # symbol -> why it must be sold
        self._broker_positions: dict[str, Decimal] = {}
        self._outage_since: datetime | None = None
        self._outage_logged: datetime | None = None
        self._active_alerts: set[tuple[str, str | None]] = set()
        self._last_pass: datetime | None = None
        self.daily: DailyRecord

    # --- lifecycle ---------------------------------------------------------
    def startup(self) -> None:
        """Rebuild state from storage, then reconcile before anything else."""
        now = self.clock.now()
        if closed := self.storage.close_abandoned_runs():
            self._say(now, f"{closed} earlier run(s) never closed; now marked INTERRUPTED")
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
        """Full pass, run once per completed bar."""
        self._guarded_pass(full=True)

    def tick(self) -> None:
        """Quick pass between bars: orders, stops and exits only."""
        self._guarded_pass(full=False)

    def _guarded_pass(self, full: bool) -> None:
        """Without the database nothing can be recorded, so no order is sent.

        The pass is abandoned and the next one starts from freshly loaded state.
        Stops already held by the broker keep working meanwhile. There is no time
        limit: giving up would also give up the end-of-day sale.
        """
        now = self.clock.now()
        try:
            self.storage.ensure_connected()
            if self._outage_since:
                # A commit may have succeeded although its reply was lost.
                self._rebuild_ledger()
            self._pass(now, full)
            if self._outage_since:
                began = self._outage_since.astimezone(ET)
                self._event(now, "DATABASE_OUTAGE", "CRITICAL", None,
                            f"recovered; it began at {began:%H:%M} ET")
                self._outage_since = self._outage_logged = None
        except StorageUnavailable as exc:
            self._outage_since = self._outage_since or now
            exposure = self._reduce_exposure_without_storage(now)
            if self._outage_logged is None or now - self._outage_logged >= OUTAGE_REMINDER:
                self._outage_logged = now
                self._say(now, "DATABASE UNAVAILABLE, no orders sent and trailing exits are NOT "
                          f"running. Still retrying. {exposure} ({exc})", logging.ERROR)

    def _reduce_exposure_without_storage(self, now: datetime) -> str:
        """Cancel our waiting purchases: one could fill with no stop behind it.

        Cancelling needs no record, because reconciliation reads the outcome from
        the broker later. Returns what the user should know about open positions.
        """
        try:
            ours = [o for o in self.broker.list_open_orders()
                    if o.client_order_id.startswith(self.order_prefix)]
            for order in ours:
                if order.side is Side.BUY:
                    self.broker.cancel_order(order.client_order_id)
                    self._say(now, f"CANCEL requested: {order.symbol} purchase, "
                              "because the database is unavailable")
            held = self.broker.get_positions()
        except BrokerError:
            return "The broker cannot be reached either; stops it already holds keep working."
        selling = {o.symbol for o in ours if o.side is Side.SELL}
        known = {*self.settings.watchlist, *self.ledger.positions}
        exposed = sorted(s for s in held if s in known and s not in selling)
        if exposed:
            return f"NO STOP at the broker for {', '.join(exposed)}: consider selling by hand."
        return "Stops at the broker keep working." if held else "No open positions."

    @property
    def storage_down(self) -> bool:
        return self._outage_since is not None

    def _pass(self, now: datetime, full: bool) -> None:
        phase = self.plan.phase_at(now)
        if self._last_pass and now - self._last_pass > self._max_gap:
            self._event(now, "LOOP_GAP", "WARNING", None,
                        f"no activity for {now - self._last_pass}; missed signals are not replayed")
        self._last_pass = now

        recon = self._reconcile(now)
        if phase in (Phase.BEFORE_STARTUP, Phase.RESEARCH, Phase.FINISHED):
            return
        in_session = phase in (Phase.TRADING, Phase.EXIT_ONLY)

        bars: dict[str, list[Bar]] = {}
        checks: dict[str, DataCheck] = {}
        priced = True
        if full:
            symbols = list(dict.fromkeys([*self.settings.watchlist, *self.ledger.positions]))
            bars, checks = self._load(symbols, now)
            self._update_positions(bars, checks)
            priced = all(checks[s].exit_problem is None for s in self.ledger.positions)
            self._update_daily(now, priced)
            if in_session:
                self._find_exit_signals(now, bars, checks)

        killed = self.settings.storage.kill_switch_path.exists()
        self._alert(now, "KILL_SWITCH", "CRITICAL", None,
                    "entries blocked; protective exits stay active" if killed else None)
        if in_session and recon.connected and self._market_open(now):
            blocked = killed or self.daily.loss_locked or not self.accepting_entries
            self._cancel_entries(now, everything=blocked)
            if self.settings.risk.flatten_minutes_before_close and now >= self._flatten_at:
                for symbol in self.ledger.positions:
                    self._exits.setdefault(symbol, "end of day: stops cannot protect overnight")
            for symbol in list(self.ledger.positions):
                self._manage_position(now, symbol)
            if full:
                self._handle_entries(now, phase, bars, checks, recon, killed, priced)
        if in_session:
            self._check_protection(now)

        if full:
            with self.storage.transaction():
                for symbol, position in self.ledger.positions.items():
                    if symbol in self.marks:
                        self.storage.save_snapshot(self.run_id, position, self.marks[symbol], now)

    def is_settled(self) -> bool:
        """No entry is still working and every position has its stop."""
        return not any(o.side is Side.BUY for o in self.storage.working_orders()) and not (
            self.unprotected()
        )

    def shutdown(self, status: str) -> None:
        """Never sells. Cancels working entries, keeps stops, reports positions."""
        now = self.clock.now()
        self.accepting_entries = False
        self.storage.ensure_connected()
        self._cancel_entries(now, everything=True)
        self._reconcile(now)
        unprotected = self.unprotected()
        for symbol, position in self.ledger.positions.items():
            if symbol in unprotected:
                self._event(now, "OPEN_UNPROTECTED", "CRITICAL", symbol,
                            f"{position.qty} shares remain open with no broker-held protection")
            else:
                self._event(now, "OPEN_WITH_STOP", "WARNING", symbol,
                            f"{position.qty} shares remain open. The broker holds a stop only until "
                            "today's close; the trailing stop and end-of-day sale are NOT running")
        self.storage.finish_run(self.run_id, status, now)
        self._say(now, f"stopped: {status}")

    # --- state updates -----------------------------------------------------
    def _reconcile(self, now: datetime) -> ReconcileResult:
        result = reconcile(self.broker, self.storage, self.ledger, self.order_prefix, now)
        if result.connected:
            self._broker_positions = result.broker_positions
        for fill in result.new_fills:
            self._say(now, f"FILL  {fill.side} {fill.qty} {fill.symbol} @ {fill.price}")
        self._alert(now, "RECONCILIATION", "CRITICAL", None, "; ".join(result.issues) or None)
        return result

    def _market_open(self, now: datetime) -> bool:
        """Ask the broker too: the calendar cannot know about a sudden closure."""
        try:
            is_open = self.broker.market_open()
        except BrokerError as exc:
            self._alert(now, "MARKET_CLOSED", "CRITICAL", None, f"clock unavailable: {exc}")
            return False
        self._alert(now, "MARKET_CLOSED", "CRITICAL", None,
                    None if is_open else "the broker says the market is closed; no orders sent")
        return is_open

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
                problem += " (the trailing stop CANNOT be evaluated)"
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
        # Set in memory first: a failed save must never leave entries unlocked.
        self.daily = replace(
            self.daily,
            ending_equity=equity,
            realized_pnl=self.ledger.realized_by_date.get(self.plan.session.date, ZERO),
            unrealized_pnl=self.ledger.unrealized(self.marks),
            loss_locked=self.daily.loss_locked or hit,
        )
        self.storage.save_daily(self.daily, now)
        self._alert(now, "DAILY_LOSS_LOCK", "CRITICAL", None,
                    f"strategy P&L ${equity - self.daily.baseline_equity:.2f}; new entries "
                    "blocked for the rest of the session" if self.daily.loss_locked else None)

    # --- entries: cancelling ---------------------------------------------------
    def _cancel_entries(self, now: datetime, everything: bool) -> None:
        """Cancel working BUY orders, or only those past their time limit."""
        ttl = timedelta(minutes=self.settings.risk.entry_order_ttl_minutes)
        for order in self.storage.working_orders():
            if order.side is Side.BUY and (everything or now - order.created_at >= ttl):
                self._cancel(now, order)

    def _cancel(self, now: datetime, order: Order) -> None:
        if order.is_ambiguous:
            return  # reconciliation must resolve it first
        try:
            self.broker.cancel_order(order.client_order_id)
            self._say(now, f"CANCEL requested: {order.purpose} {order.symbol}")
        except BrokerError as exc:
            self._event(now, "CANCEL_FAILED", "CRITICAL", order.symbol, str(exc))

    # --- open positions ------------------------------------------------------
    def _find_exit_signals(
        self, now: datetime, bars: dict[str, list[Bar]], checks: dict[str, DataCheck]
    ) -> None:
        for symbol, position in self.ledger.positions.items():
            if checks[symbol].exit_problem:
                continue
            view = PositionView(position.avg_price, position.peak_price)
            signal = evaluate(bars[symbol], self.settings.strategy, view)
            if signal.action is Action.EXIT_CANDIDATE:
                self.storage.save_signal(self.run_id, signal, now)
                self._exits.setdefault(symbol, signal.reason)

    def _manage_position(self, now: datetime, symbol: str) -> None:
        """Take one safe action towards 'covered by a stop' or 'sold'."""
        working = [o for o in self.storage.working_orders() if o.symbol == symbol]
        if any(o.is_ambiguous or o.purpose is Purpose.EXIT for o in working):
            return  # wait for the answer, or for the sale to finish

        history = self.storage.symbol_orders(symbol)
        last_buy = max(i for i, o in enumerate(history) if o.side is Side.BUY)
        sells = history[last_buy + 1 :]
        stops = [o for o in sells if o.purpose is Purpose.STOP]
        sales = [o for o in sells if o.purpose is Purpose.EXIT]
        stop_refused = bool(stops) and stops[-1].status is OrderStatus.REJECTED
        if stop_refused:
            self._exits.setdefault(symbol, "the broker refused a protective stop")
        sale_refused = (
            bool(sales)
            and sales[-1].status is OrderStatus.REJECTED
            and now - sales[-1].created_at < EXIT_RETRY_DELAY
        )
        if sale_refused and stop_refused:
            return  # neither works; retry the sale after the delay
        selling = symbol in self._exits and not sale_refused  # otherwise put the stop back

        entry_working = any(o.side is Side.BUY for o in working)
        if not selling and not entry_working and self._covered(symbol, working):
            return
        if working:
            # An unfinished entry goes too: its size is still changing, and a
            # broker may refuse opposite orders in the same symbol.
            for order in working:
                self._cancel(now, order)
            recon = self._reconcile(now)
            still_working = any(o.symbol == symbol for o in self.storage.working_orders())
            if not recon.connected or still_working or symbol not in self.ledger.positions:
                return  # not confirmed yet, or the stop filled first

        position = self.ledger.positions[symbol]
        qty = self._sellable(symbol)
        if qty <= 0:
            self._event(now, "EXIT_DELAYED", "CRITICAL", symbol, "broker reports no shares to sell")
            return
        if selling:
            self._submit(now, symbol, Purpose.EXIT, OrderType.MARKET, qty, self._exits[symbol])
        else:
            if stops:
                self._event(now, "STOP_REPLACED", "WARNING", symbol,
                            f"the previous stop ended as {stops[-1].status}")
            level = risk.protective_stop_price(
                position.avg_price, self.settings.strategy.stop_loss_pct
            )
            status = self._submit(
                now, symbol, Purpose.STOP, OrderType.STOP, qty,
                f"protective stop {level} for entry {position.avg_price:.4f}", stop=level,
            )
            if status is OrderStatus.REJECTED:
                self._manage_position(now, symbol)  # sees the refusal and sells right away

    def _sellable(self, symbol: str) -> Decimal:
        """Never more than the broker says is there: that would be a short."""
        return min(self.ledger.positions[symbol].qty, self._broker_positions.get(symbol, ZERO))

    def _covered(self, symbol: str, working: list[Order]) -> bool:
        stopped = sum(
            (o.remaining_qty for o in working
             if o.symbol == symbol and o.purpose is Purpose.STOP and not o.is_ambiguous),
            ZERO,
        )
        return stopped > 0 and stopped == self._sellable(symbol)

    def unprotected(self) -> list[str]:
        """Held symbols without a stop. Day stops protect nothing after the close."""
        if self.clock.now() >= self.plan.session.close:
            return list(self.ledger.positions)
        working = self.storage.working_orders()
        return [s for s in self.ledger.positions if not self._covered(s, working)]

    def _check_protection(self, now: datetime) -> None:
        exposed = set(self.unprotected())
        selling = {o.symbol for o in self.storage.working_orders() if o.purpose is Purpose.EXIT}
        for symbol in {*self.settings.watchlist, *self.ledger.positions}:
            missing = symbol in exposed and symbol not in selling
            self._alert(now, "UNPROTECTED", "CRITICAL", symbol,
                        "position has no working stop right now" if missing else None)
        self._exits = {s: why for s, why in self._exits.items() if s in self.ledger.positions}

    # --- entries: placing ------------------------------------------------------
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
            working = self.storage.working_orders()
            session = self.storage.session_orders(today)
            buys = [o for o in working if o.side is Side.BUY]
            order_id = self._order_id(f"{symbol}|{Purpose.ENTRY}|{signal.bar_end}")
            ctx = risk.EntryContext(
                phase=phase,
                price=signal.price,
                kill_switch=killed,
                loss_locked=self.daily.loss_locked,
                data_problem=checks[symbol].entry_problem,
                unpriced_positions=not priced,
                blocking_issues=tuple(dict.fromkeys(
                    [*recon.issues,
                     *(f"order {o.client_order_id} is unresolved" for o in working
                       if o.is_ambiguous)]
                )),
                unprotected=tuple(self.unprotected()),
                stop_refused_today=any(
                    o.purpose is Purpose.STOP and o.status is OrderStatus.REJECTED for o in session
                ),
                already_exposed=any(o.symbol == symbol for o in working),
                duplicate_signal=self.storage.get_order(order_id) is not None,
                open_exposures=len(self.ledger.positions.keys() | {o.symbol for o in buys}),
                # Everything except a definite "never placed" counts.
                entries_today=sum(
                    o.side is Side.BUY
                    and o.status not in (OrderStatus.REJECTED, OrderStatus.NOT_FOUND)
                    for o in session
                ),
                settled_cash=self.ledger.settled_cash(today),
                reserved_cash=sum((o.remaining_qty * (o.limit_price or ZERO) for o in buys), ZERO),
            )
            decision = risk.check_entry(ctx, self.settings.risk)
            if decision.approved:
                try:
                    problem = self.broker.entry_problem(symbol)
                except BrokerError as exc:
                    problem = f"could not check the asset: {exc}"
                if problem:
                    decision = risk.EntryDecision((problem,))
            if not decision.approved:
                self._event(now, "ENTRY_REFUSED", "WARNING", symbol, "; ".join(decision.reasons))
                continue
            self._submit(now, symbol, Purpose.ENTRY, OrderType.LIMIT, decision.qty, signal.reason,
                         limit=decision.limit_price, order_id=order_id)

    # --- submitting ------------------------------------------------------------
    def _order_id(self, key: str) -> str:
        """The same key always gives the same ID, even after a restart."""
        return self.order_prefix + _digest(key, 24)

    def _submit(
        self,
        now: datetime,
        symbol: str,
        purpose: Purpose,
        order_type: OrderType,
        qty: Decimal,
        reason: str,
        limit: Decimal | None = None,
        stop: Decimal | None = None,
        order_id: str | None = None,
    ) -> OrderStatus | None:
        """Save, then send. Returns the resulting status, or None for a duplicate."""
        if order_id is None:
            # Numbered by saved orders, so a retry is new but a replay is not.
            number = len(self.storage.symbol_orders(symbol))
            order_id = self._order_id(f"{symbol}|{purpose}|{number}")
        side = Side.BUY if purpose is Purpose.ENTRY else Side.SELL
        order = Order(
            client_order_id=order_id,
            symbol=symbol,
            side=side,
            order_type=order_type,
            qty=qty,
            limit_price=limit,
            stop_price=stop,
            session_date=self.plan.session.date,
            created_at=now,
            reason=reason,
            purpose=purpose,
        )
        try:
            self.storage.insert_order(self.run_id, order)  # saved BEFORE submission
        except DuplicateOrderError:
            self._event(now, "DUPLICATE_ORDER", "WARNING", symbol,
                        "this order was already recorded; not resubmitted")
            return None
        try:
            accepted = self.broker.submit_order(order)
        except OrderRejected as exc:
            self.storage.update_order(replace(order, status=OrderStatus.REJECTED), now)
            severity = "WARNING" if purpose is Purpose.ENTRY else "CRITICAL"
            self._event(now, "ORDER_REJECTED", severity, symbol, f"{purpose}: {exc}")
            return OrderStatus.REJECTED
        except BrokerError as exc:
            self.storage.update_order(replace(order, status=OrderStatus.UNKNOWN), now)
            self._event(now, "ORDER_AMBIGUOUS", "CRITICAL", symbol,
                        f"{purpose}: {exc}; will reconcile, not retry")
            return OrderStatus.UNKNOWN
        # Fills are recorded only by reconciliation, so the status starts here.
        self.storage.update_order(
            replace(order, status=OrderStatus.ACCEPTED, broker_order_id=accepted.broker_order_id),
            now,
        )
        price = f"limit {limit}" if limit is not None else f"stop {stop}" if stop else "market"
        self._say(now, f"ORDER {side} {qty} {symbol} {price} ({reason})")
        return OrderStatus.ACCEPTED

    # --- logging -----------------------------------------------------------
    def _alert(
        self, now: datetime, kind: str, severity: str, symbol: str | None, message: str | None
    ) -> None:
        """Record a continuing condition once when it starts, not every bar."""
        key = (kind, symbol)
        if message is None:
            self._active_alerts.discard(key)
        elif key not in self._active_alerts:
            self._event(now, kind, severity, symbol, message)
            self._active_alerts.add(key)  # last, so that a failed save is tried again

    def _event(
        self, now: datetime, kind: str, severity: str, symbol: str | None, message: str
    ) -> None:
        self.storage.save_event(self.run_id, RiskEvent(kind, severity, symbol, message, now))
        text = f"{kind} {symbol or ''} {message}".replace("  ", " ")
        self._say(now, text, logging.ERROR if severity == "CRITICAL" else logging.WARNING)

    def record_failure(self, error: Exception) -> None:
        """Note an unexpected error. Only its type: a message could hold anything."""
        now = self.clock.now()
        self._event(now, "SESSION_FAILED", "CRITICAL", None,
                    f"the bot stopped on {type(error).__name__}; see the terminal")
        self.storage.finish_run(self.run_id, "FAILED", now)

    @staticmethod
    def _say(now: datetime, text: str, level: int = logging.INFO) -> None:
        log.log(level, "[%s] %s", now.astimezone(ET).strftime("%m-%d %H:%M ET"), text)


def _digest(text: str, length: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:length]
