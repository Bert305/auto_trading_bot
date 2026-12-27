"""Deterministic entry gate. Pure functions; every refusal carries its reasons.

Exits never pass through here, so no entry limit can hold one back.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from .config import RiskConfig
from .models import ZERO
from .scheduler import Phase

CENT = Decimal("0.01")
QTY_STEP = Decimal("0.000001")


@dataclass(frozen=True)
class EntryContext:
    phase: Phase
    price: Decimal
    kill_switch: bool
    loss_locked: bool
    data_problem: str | None
    unpriced_positions: bool
    blocking_issues: tuple[str, ...]  # unresolved orders, mismatches, disconnects
    unprotected: tuple[str, ...]  # held without a full protective stop
    stop_refused_today: bool
    already_exposed: bool  # position or working order in this symbol
    duplicate_signal: bool
    open_exposures: int  # positions plus symbols with a working entry order
    entries_today: int
    settled_cash: Decimal
    reserved_cash: Decimal


@dataclass(frozen=True)
class EntryDecision:
    reasons: tuple[str, ...]  # empty means approved
    qty: Decimal = ZERO
    limit_price: Decimal = ZERO

    @property
    def approved(self) -> bool:
        return not self.reasons


def check_entry(ctx: EntryContext, cfg: RiskConfig) -> EntryDecision:
    reasons = list(ctx.blocking_issues)
    if ctx.phase is not Phase.TRADING:
        reasons.append(f"entries are not allowed in phase {ctx.phase}")
    if ctx.kill_switch:
        reasons.append("kill switch is on")
    if ctx.loss_locked:
        reasons.append("daily loss threshold reached")
    if ctx.data_problem:
        reasons.append(ctx.data_problem)
    if ctx.unpriced_positions:
        reasons.append("an open position has no valid price, so daily P&L is unknown")
    if ctx.unprotected:
        reasons.append(f"positions without a working stop: {', '.join(ctx.unprotected)}")
    if ctx.stop_refused_today:
        reasons.append("the broker refused a protective stop today")
    if ctx.already_exposed:
        reasons.append("already holding or ordering this symbol")
    if ctx.duplicate_signal:
        reasons.append("duplicate signal: an order for this bar already exists")
    if ctx.open_exposures >= cfg.max_open_positions:
        reasons.append(f"maximum {cfg.max_open_positions} open positions")
    if ctx.entries_today >= cfg.max_entries_per_day:
        reasons.append(f"maximum {cfg.max_entries_per_day} entries per day")
    if not ctx.price.is_finite() or ctx.price <= 0:
        return EntryDecision((*reasons, "invalid price"))

    # Size against the limit price, the worst price the order can fill at.
    limit = (ctx.price * (1 + cfg.entry_limit_buffer_pct)).quantize(CENT, ROUND_DOWN)
    budget = min(cfg.max_position, ctx.settled_cash - ctx.reserved_cash - cfg.min_cash_reserve)
    if limit <= 0:
        return EntryDecision((*reasons, "price too low to form a limit order"))
    qty = (max(budget, ZERO) / limit).quantize(QTY_STEP, ROUND_DOWN)
    if qty * limit < cfg.min_order_notional:
        reasons.append(f"insufficient settled cash above the reserve (budget {budget:.2f})")
    if reasons:
        return EntryDecision(tuple(reasons))
    return EntryDecision((), qty, limit)


def loss_threshold_hit(equity: Decimal, baseline: Decimal, cfg: RiskConfig) -> bool:
    return equity - baseline <= -cfg.daily_loss_limit


def protective_stop_price(avg_price: Decimal, stop_loss_pct: Decimal) -> Decimal:
    """Whole cents, rounded up: the stop is never looser than configured."""
    return (avg_price * (1 - stop_loss_pct)).quantize(CENT, ROUND_UP)
