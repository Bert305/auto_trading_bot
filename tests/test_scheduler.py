from datetime import UTC, date, datetime, timedelta

import pytest

from trading_bot.scheduler import (
    ET,
    CalendarError,
    Phase,
    SessionPlan,
    SimulatedClock,
    StaticNyseCalendar,
    settlement_date,
)

CAL = StaticNyseCalendar()


def test_open_follows_daylight_saving():
    assert CAL.session(date(2026, 3, 6)).open == datetime(2026, 3, 6, 14, 30, tzinfo=UTC)
    assert CAL.session(date(2026, 3, 9)).open == datetime(2026, 3, 9, 13, 30, tzinfo=UTC)


def test_closed_days_and_unknown_years():
    assert CAL.session(date(2026, 12, 25)) is None
    assert CAL.session(date(2026, 12, 26)) is None
    with pytest.raises(CalendarError):
        CAL.session(date(2030, 1, 2))


@pytest.mark.parametrize(("day", "close_hour"), [(date(2026, 6, 16), 16), (date(2026, 11, 27), 13)])
def test_phases_follow_the_actual_close(day, close_hour):
    session = CAL.session(day)
    plan = SessionPlan.build(session, 15)
    close = session.close
    assert close.astimezone(ET).hour == close_hour
    minute = timedelta(minutes=1)
    assert plan.phase_at(session.open - 31 * minute) is Phase.BEFORE_STARTUP
    assert plan.phase_at(session.open - minute) is Phase.RESEARCH
    assert plan.phase_at(session.open) is Phase.TRADING
    assert plan.phase_at(close - 16 * minute) is Phase.TRADING
    assert plan.phase_at(close - 15 * minute) is Phase.EXIT_ONLY
    assert plan.phase_at(close) is Phase.REPORTING
    assert plan.phase_at(close + 30 * minute) is Phase.FINISHED


def test_settlement_skips_weekends_and_holidays():
    assert settlement_date(CAL, date(2026, 7, 2), 1) == date(2026, 7, 6)


def test_naive_datetimes_are_refused():
    with pytest.raises(ValueError):
        SimulatedClock(datetime(2026, 6, 16, 9, 0))
