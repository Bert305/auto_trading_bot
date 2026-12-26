from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from trading_bot.market_data import make_bars
from trading_bot.models import Action
from trading_bot.strategy import PositionView, evaluate, exit_threshold

START = datetime(2026, 6, 16, 13, 30, tzinfo=UTC)


def actions(closes, params):
    bars = make_bars("X", START, [D(c) for c in ["100"] * 20 + closes], timedelta(minutes=5))
    return [evaluate(bars[: i + 1], params).action.value[0] for i in range(20, len(bars))]


@pytest.fixture
def params(settings):
    return settings.strategy


def test_warm_up_holds(params):
    bars = make_bars("X", START, [D(100)] * 20, timedelta(minutes=5))
    assert "warming up" in evaluate(bars, params).reason


def test_dip_then_recovery_signals_exactly_once(params):
    # B = BUY_CANDIDATE, H = HOLD. 95 begins the dip; 95.88 = 94 * 1.02.
    assert actions(["95.01", "95", "94", "95.87", "95.88", "97"], params) == list("HHHHBH")


def test_no_second_signal_until_rearmed(params):
    assert actions(["94", "96", "90", "93"], params) == list("HBHH")


def test_expiry(params):
    quick = replace(params, episode_expiry_bars=2)
    assert actions(["94", "94", "96"], quick) == list("HHB")
    assert actions(["94", "94", "94", "96"], quick) == list("HHHH")


def test_reset_when_reference_high_is_regained(params):
    assert actions(["94", "100"], params) == list("HH")


def test_moving_average_filter(params):
    # 96 is below the 20-bar average (about 99.5), so the filter holds it back.
    assert actions(["94", "96"], replace(params, ma_filter_bars=20)) == list("HH")


def test_tighter_stop_wins(params):
    level, name = exit_threshold(PositionView(D(100), D(100)), params)
    assert (level, name) == (D(98), "stop-loss")
    level, name = exit_threshold(PositionView(D(100), D(110)), params)
    assert (level, name) == (D("106.70"), "trailing stop")


@pytest.mark.parametrize(
    ("close", "action"), [("106.71", Action.HOLD), ("106.70", Action.EXIT_CANDIDATE)]
)
def test_trailing_stop_boundary(params, close, action):
    bars = make_bars("X", START, [D(close)], timedelta(minutes=5))
    assert evaluate(bars, params, PositionView(D(100), D(110))).action is action
