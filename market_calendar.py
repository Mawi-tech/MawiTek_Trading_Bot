"""
market_calendar.py — when does today's regular session actually close?

WHY THIS EXISTS
---------------
Every executor used to hard-code its window ("9:35 to 15:15") and ask the
broker clock only whether the market was open *right now*. Two failures came
out of that:

  * HFT's "market open" window ended at 15:15, which was also its EOD-flatten
    time. After 15:15 the loop took the "market closed" branch and never
    reached the flatten code — a 0-DTE scalp with a 60-minute rule was carried
    overnight and closed the next morning down ~97%.
  * On a half-day (13:00 close) a fixed 15:15 flatten is two hours after the
    options stopped trading.

This module answers "what are today's session bounds" once, from the broker's
market calendar when it is readable, else from the published NYSE rules, so
every cutoff (entry stop, flatten) can be expressed as an offset from the REAL
close.

Public API
----------
    session_for(day) -> Session | None      None = exchange closed that day
    current_session(now=None) -> Session | None
    Session.open / Session.close (tz-aware ET datetimes), Session.source

Rule-based fallback covers the NYSE full-day holidays (with weekend
observance) and the three regular early closes (13:00 ET): July 3 when it is a
trading weekday, the day after Thanksgiving, and December 24 when it is a
trading weekday. It does NOT know one-off closures (national days of
mourning); the broker calendar does, which is why it is consulted first.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

from utils import EASTERN, now_est

REGULAR_OPEN = datetime.time(9, 30)
REGULAR_CLOSE = datetime.time(16, 0)
EARLY_CLOSE = datetime.time(13, 0)


@dataclass(frozen=True)
class Session:
    day: datetime.date
    open: datetime.datetime
    close: datetime.datetime
    source: str          # "broker_calendar" | "nyse_rules"

    @property
    def is_early_close(self) -> bool:
        return self.close.time() < REGULAR_CLOSE

    def contains(self, t: datetime.datetime) -> bool:
        return self.open <= t <= self.close


# ─── Rule-based NYSE calendar ─────────────────────────────────────────────────

def _easter(year: int) -> datetime.date:
    """Gregorian Easter Sunday (anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return datetime.date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> datetime.date:
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(weekday - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def _last_weekday(year: int, month: int, weekday: int) -> datetime.date:
    d = (datetime.date(year, month + 1, 1) if month < 12 else datetime.date(year + 1, 1, 1))
    d -= datetime.timedelta(days=1)
    return d - datetime.timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: datetime.date) -> datetime.date:
    """Saturday holiday → Friday; Sunday holiday → Monday."""
    if d.weekday() == 5:
        return d - datetime.timedelta(days=1)
    if d.weekday() == 6:
        return d + datetime.timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set[datetime.date]:
    hol = {
        _nth_weekday(year, 1, 0, 3),        # MLK Day
        _nth_weekday(year, 2, 0, 3),        # Presidents Day
        _easter(year) - datetime.timedelta(days=2),   # Good Friday
        _last_weekday(year, 5, 0),          # Memorial Day
        _nth_weekday(year, 9, 0, 1),        # Labor Day
        _nth_weekday(year, 11, 3, 4),       # Thanksgiving
        _observed(datetime.date(year, 7, 4)),
        _observed(datetime.date(year, 12, 25)),
    }
    if year >= 2022:
        hol.add(_observed(datetime.date(year, 6, 19)))   # Juneteenth
    # New Year's Day: NYSE does not observe on the prior Friday when Jan 1 is a
    # Saturday (it would fall in the previous year), only the Monday rule.
    ny = datetime.date(year, 1, 1)
    if ny.weekday() == 6:
        hol.add(ny + datetime.timedelta(days=1))
    elif ny.weekday() != 5:
        hol.add(ny)
    return hol


def _early_close_days(year: int) -> set[datetime.date]:
    days = {_nth_weekday(year, 11, 3, 4) + datetime.timedelta(days=1)}   # day after Thanksgiving
    for d in (datetime.date(year, 7, 3), datetime.date(year, 12, 24)):
        if d.weekday() < 5:
            days.add(d)
    return days


def _rules_session(day: datetime.date) -> Session | None:
    if day.weekday() >= 5 or day in nyse_holidays(day.year):
        return None
    close_t = EARLY_CLOSE if day in _early_close_days(day.year) else REGULAR_CLOSE
    return Session(
        day=day,
        open=datetime.datetime.combine(day, REGULAR_OPEN, tzinfo=EASTERN),
        close=datetime.datetime.combine(day, close_t, tzinfo=EASTERN),
        source="nyse_rules",
    )


# ─── Broker calendar ──────────────────────────────────────────────────────────

def _parse_hhmm(s: str) -> datetime.time | None:
    try:
        h, m = str(s).split(":")[:2]
        return datetime.time(int(h), int(m))
    except (TypeError, ValueError):
        return None


def _broker_session(day: datetime.date) -> tuple[bool, Session | None]:
    """(known, session). known=False when the broker calendar can't answer."""
    try:
        from tradier_client import get_market_calendar
        days = get_market_calendar(day.year, day.month)
    except Exception:
        return False, None
    for rec in days:
        if rec.get("date") != day.isoformat():
            continue
        if str(rec.get("status", "")).lower() != "open":
            return True, None
        block = rec.get("open") or {}
        start, end = _parse_hhmm(block.get("start")), _parse_hhmm(block.get("end"))
        if not start or not end:
            return False, None
        return True, Session(
            day=day,
            open=datetime.datetime.combine(day, start, tzinfo=EASTERN),
            close=datetime.datetime.combine(day, end, tzinfo=EASTERN),
            source="broker_calendar",
        )
    return False, None


# ─── Public API ───────────────────────────────────────────────────────────────

def session_for(day: datetime.date) -> Session | None:
    """Regular-session bounds for `day`, or None when the exchange is closed."""
    known, sess = _broker_session(day)
    if known:
        return sess
    return _rules_session(day)


def current_session(now: datetime.datetime | None = None) -> Session | None:
    """Today's session (whether or not `now` is inside it), None on a closed day."""
    now = now or now_est()
    return session_for(now.astimezone(EASTERN).date())


def previous_session(day: datetime.date, max_back: int = 10) -> Session | None:
    """The most recent session strictly before `day`."""
    d = day
    for _ in range(max_back):
        d -= datetime.timedelta(days=1)
        s = session_for(d)
        if s:
            return s
    return None
