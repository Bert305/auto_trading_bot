"""Clocks, exchange calendar and session phases.

Exchange times are built in America/New_York and converted by zoneinfo, so
daylight saving is handled without any hardcoded UTC offset.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Protocol
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


class CalendarError(ValueError):
    """The calendar has no trustworthy data for the requested date."""


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class SimulatedClock:
    def __init__(self, start: datetime) -> None:
        self.set(start)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        if value.tzinfo is None:
            raise ValueError("clock needs a timezone-aware datetime")
        self._now = value.astimezone(UTC)


@dataclass(frozen=True)
class Session:
    date: date
    open: datetime
    close: datetime


class Calendar(Protocol):
    def session(self, day: date) -> Session | None:
        """The session for an ET date, or None if the exchange is closed."""
        ...


class StaticNyseCalendar:
    """Offline calendar for simulation and tests.

    Unscheduled closures cannot be known in advance, so Phase 2 must use
    Alpaca's calendar and clock instead. Years not listed here raise an error
    rather than being guessed.
    """

    YEARS = (2026, 2027)
    HOLIDAYS = frozenset(
        date.fromisoformat(d)
        for d in (
            "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
            "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
            "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
            "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
        )
    )
    EARLY_CLOSES = frozenset(
        date.fromisoformat(d) for d in ("2026-11-27", "2026-12-24", "2027-11-26")
    )

    def session(self, day: date) -> Session | None:
        if day.year not in self.YEARS:
            raise CalendarError(f"No calendar data for {day.year}; covered years: {self.YEARS}")
        if day.weekday() >= 5 or day in self.HOLIDAYS:
            return None
        close = time(13, 0) if day in self.EARLY_CLOSES else time(16, 0)
        return Session(
            day,
            datetime.combine(day, time(9, 30), ET).astimezone(UTC),
            datetime.combine(day, close, ET).astimezone(UTC),
        )


def adjacent_session(calendar: Calendar, day: date, step: int) -> Session:
    """Nearest session strictly after (step=1) or before (step=-1) a date."""
    for _ in range(15):
        day += timedelta(days=step)
        if found := calendar.session(day):
            return found
    raise CalendarError("No session found within 15 days")


def settlement_date(calendar: Calendar, trade_date: date, days: int) -> date:
    for _ in range(days):
        trade_date = adjacent_session(calendar, trade_date, 1).date
    return trade_date


class Phase(StrEnum):
    BEFORE_STARTUP = "BEFORE_STARTUP"
    RESEARCH = "RESEARCH"  # warm up and reconcile; no orders
    TRADING = "TRADING"  # entries and exits
    EXIT_ONLY = "EXIT_ONLY"  # final minutes: exits only
    REPORTING = "REPORTING"  # after the close; no orders
    FINISHED = "FINISHED"


@dataclass(frozen=True)
class SessionPlan:
    session: Session
    startup: datetime
    entry_cutoff: datetime
    shutdown: datetime

    @classmethod
    def build(cls, session: Session, no_entry_last_minutes: int) -> SessionPlan:
        half_hour = timedelta(minutes=30)
        return cls(
            session,
            session.open - half_hour,
            session.close - timedelta(minutes=no_entry_last_minutes),
            session.close + half_hour,
        )

    def phase_at(self, now: datetime) -> Phase:
        if now < self.startup:
            return Phase.BEFORE_STARTUP
        if now < self.session.open:
            return Phase.RESEARCH
        if now < min(self.entry_cutoff, self.session.close):
            return Phase.TRADING
        if now < self.session.close:
            return Phase.EXIT_ONLY
        if now < self.shutdown:
            return Phase.REPORTING
        return Phase.FINISHED
