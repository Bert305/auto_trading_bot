"""Deterministic dip-and-recovery strategy (research only, not proven profitable).

Pure functions: same bars in, same signal out. No clock, network or database.

A dip episode, evaluated on completed bars in order:

* reference high: highest HIGH of the `lookback_bars` bars BEFORE this bar.
* begins:  close <= reference high * (1 - dip_pct), while "armed". The
           reference high is frozen and the episode low starts at that bar's low.
* low:     lowest LOW since the episode began. A bar's close always comes after
           its low, so comparing the two uses no future information.
* signal:  on any LATER bar, close >= episode low * (1 + recovery_pct) and the
           optional moving-average filter passes. This consumes the episode.
* resets:  close is back at or above the frozen reference high.
* expires: more than `episode_expiry_bars` bars since it began.

After an episode ends the strategy is disarmed until some bar closes above the
dip threshold again, so one long slump cannot produce a string of entries.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .config import StrategyConfig
from .models import Action, Bar, Signal


@dataclass(frozen=True)
class PositionView:
    """The only position facts the strategy needs."""

    entry_price: Decimal
    peak_price: Decimal


def evaluate(
    bars: Sequence[Bar], params: StrategyConfig, position: PositionView | None = None
) -> Signal:
    """Evaluate the most recent completed bar. `bars` must be oldest first."""
    if not bars:
        raise ValueError("evaluate needs at least one bar")
    action, reason = (
        _evaluate_exit(bars[-1].close, params, position)
        if position
        else _evaluate_entry(bars, params)
    )
    last = bars[-1]
    return Signal(last.symbol, action, reason, last.close, last.end)


def exit_threshold(position: PositionView, params: StrategyConfig) -> tuple[Decimal, str]:
    """The tighter (higher) of the fixed stop-loss and the trailing stop."""
    stop = position.entry_price * (1 - params.stop_loss_pct)
    trail = position.peak_price * (1 - params.trailing_stop_pct)
    return (trail, "trailing stop") if trail > stop else (stop, "stop-loss")


def _evaluate_exit(
    price: Decimal, params: StrategyConfig, position: PositionView
) -> tuple[Action, str]:
    level, name = exit_threshold(position, params)
    if price <= level:
        return Action.EXIT_CANDIDATE, f"close {price} <= {name} {level:.4f}"
    return Action.HOLD, f"close {price} above {name} {level:.4f}"


def _evaluate_entry(bars: Sequence[Bar], params: StrategyConfig) -> tuple[Action, str]:
    needed = max(params.lookback_bars + 1, params.ma_filter_bars)
    if len(bars) < needed:
        return Action.HOLD, f"warming up: {len(bars)} of {needed} bars"

    armed = True
    in_dip = False
    began = 0
    dip_high = dip_low = Decimal(0)
    action, reason = Action.HOLD, "no dip episode"

    for i in range(params.lookback_bars, len(bars)):
        bar = bars[i]
        action = Action.HOLD
        if in_dip:
            dip_low = min(dip_low, bar.low)
            target = dip_low * (1 + params.recovery_pct)
            if i - began > params.episode_expiry_bars:
                in_dip, reason = False, "dip episode expired"
            elif bar.close >= dip_high:
                in_dip, reason = False, "dip episode reset: price regained the reference high"
            elif bar.close < target:
                reason = f"in dip: close {bar.close} below recovery target {target:.4f}"
            elif not _passes_ma(bars, i, params.ma_filter_bars):
                reason = "recovered, but below the moving-average filter"
            else:
                in_dip = False
                action = Action.BUY_CANDIDATE
                reason = (
                    f"recovered to {bar.close} from low {dip_low} "
                    f"after a dip from {dip_high}"
                )
            continue

        high = max(b.high for b in bars[i - params.lookback_bars : i])
        dipped = bar.close <= high * (1 - params.dip_pct)
        if not dipped:
            armed, reason = True, "no dip episode"
        elif armed:
            armed, in_dip, began = False, True, i
            dip_high, dip_low = high, bar.low
            reason = f"dip episode began: close {bar.close} vs reference high {high}"
        else:
            reason = "disarmed until price closes above the dip threshold"
    return action, reason


def _passes_ma(bars: Sequence[Bar], i: int, length: int) -> bool:
    if length == 0:
        return True
    if i + 1 < length:
        return False
    window = bars[i + 1 - length : i + 1]
    return bars[i].close >= sum(b.close for b in window) / length
