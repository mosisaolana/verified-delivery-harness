"""Fixed frame file: date arithmetic for rules, shared by the app and the examiner's checks.

Neither the builder nor the examiner does month or day arithmetic freehand. Conventions (unless the mold's
parameters say otherwise, e.g. "boundary_inclusive": true):
  - "within the first N months of <start>"  <=>  at <  add_months(start, N)    (exactly N months later is NOT within)
  - "after N months" / "N months or more"   <=>  at >= add_months(start, N)
  - "within N days of <start>"              <=>  at <= start + N days        (day N is still within)
  - add_months clamps to the month's last day (Jan 31 + 1 month = Feb 28/29).
  - a change "from <moment>": on_or_after(request_time, config["change_effective_from"]); when either side is a
    bare date the days are compared (a request ON the change day follows the new rule), else full timestamps
Dates are "YYYY-MM-DD" strings (a longer ISO timestamp is cut to its date). Helpers return Day, a date that
also equals its "YYYY-MM-DD" string; decisions should still hold dates as strings (dates.iso(x)).
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone


class Day(date):
    """A date that also equals its "YYYY-MM-DD" string, so a check comparing a helper's result with the app's
    string output (or the other way round) compares the day, not the type. Day("2025-03-01") and Day(a_date) work
    too (gym rehearsal 5: six builds in a row crashed on dates.Day(now) with a string)."""

    def __new__(cls, *args, **kw):
        if len(args) == 1 and not kw:
            x = args[0]
            if isinstance(x, date):
                return date.__new__(cls, x.year, x.month, x.day)
            if isinstance(x, str):
                v = date.fromisoformat(x.strip()[:10])
                return date.__new__(cls, v.year, v.month, v.day)
        return date.__new__(cls, *args, **kw)

    def _o(self, other):
        if isinstance(other, str):
            try:
                return date.fromisoformat(other[:10])
            except ValueError:
                return None
        return other if isinstance(other, date) else None

    def __eq__(self, other):
        o = self._o(other)
        return NotImplemented if o is None else date.__eq__(date(self.year, self.month, self.day), o)

    def __ne__(self, other):
        r = self.__eq__(other)
        return r if r is NotImplemented else not r

    def __lt__(self, other):
        o = self._o(other)
        return NotImplemented if o is None else date(self.year, self.month, self.day) < o

    def __le__(self, other):
        o = self._o(other)
        return NotImplemented if o is None else date(self.year, self.month, self.day) <= o

    def __gt__(self, other):
        o = self._o(other)
        return NotImplemented if o is None else date(self.year, self.month, self.day) > o

    def __ge__(self, other):
        o = self._o(other)
        return NotImplemented if o is None else date(self.year, self.month, self.day) >= o

    __hash__ = date.__hash__

    def __str__(self):
        return self.isoformat()


def _day(x: date) -> Day:
    return Day(x.year, x.month, x.day)


def d(x) -> Day:
    if isinstance(x, date):
        return _day(x)
    return _day(date.fromisoformat(str(x)[:10]))


def add_months(start, n: int) -> date:
    s = d(start)
    m = s.month - 1 + n
    y, m = s.year + m // 12, m % 12 + 1
    return Day(y, m, min(s.day, calendar.monthrange(y, m)[1]))


def add_days(start, n: int) -> date:
    return _day(d(start) + timedelta(days=n))


class IsoDay(str):
    """A "YYYY-MM-DD" string that also has .year/.month/.day and date arithmetic through the helpers, because
    builders read iso() as "parse an ISO date" and then use the result as a date (gym rehearsal 2026-12-17:
    `start = dates.iso(closure_start); start.month` crashed)."""

    @property
    def _d(self) -> "Day":
        return d(str(self))

    year = property(lambda self: self._d.year)
    month = property(lambda self: self._d.month)
    day = property(lambda self: self._d.day)

    def replace(self, **kw) -> "Day":
        return _day(self._d.replace(**kw))

    def weekday(self) -> int:
        return self._d.weekday()

    def __add__(self, other):
        return _day(self._d + other) if isinstance(other, timedelta) else str.__add__(self, other)

    def __sub__(self, other):
        if isinstance(other, timedelta):
            return _day(self._d - other)
        return self._d - d(other)


def iso(x) -> str:
    """The day as a "YYYY-MM-DD" string (usable as a date too: .month, .replace(), comparisons)."""
    return IsoDay(d(x).isoformat())


def days_between(start, end) -> int:
    """end - start in days (negative if end is earlier)."""
    return (d(end) - d(start)).days


def full_months_between(start, end) -> int:
    """Whole calendar months from start to end (0 if end is earlier)."""
    s, e = d(start), d(end)
    if e < s:
        return 0
    n = (e.year - s.year) * 12 + (e.month - s.month)
    return n if add_months(s, n) <= e else n - 1


def within_months(start, at, n: int, inclusive: bool = False) -> bool:
    """Is `at` within the first n months after `start`? Exactly n months later counts only if inclusive.
    Order matters: start is the EARLIER date (joined, purchased, opened), at is the later one (request, now).
    A call with `at` before `start` is almost always swapped arguments, so it raises instead of answering True."""
    if d(at) < d(start):
        raise ValueError(f"within_months(start={iso(start)}, at={iso(at)}, n={n}): `at` is before `start`. "
                         f"The arguments look swapped: call within_months(<earlier date, e.g. joined>, "
                         f"<later date, e.g. request>, {n}).")
    limit = add_months(start, n)
    return d(at) <= limit if inclusive else d(at) < limit


def within_days(start, at, n: int, inclusive: bool = True) -> bool:
    """Is `at` within n days after `start`? Day n counts unless inclusive is False."""
    k = days_between(start, at)
    return 0 <= k <= n if inclusive else 0 <= k < n


def _moment(x):
    """(is_bare_date, value): a datetime (UTC) when x carries a time, else a date."""
    if isinstance(x, datetime):
        return False, (x if x.tzinfo else x.replace(tzinfo=timezone.utc))
    if isinstance(x, date):
        return True, date(x.year, x.month, x.day)
    s = str(x).strip()
    if len(s) <= 10 or "T" not in s.upper() and " " not in s:
        return True, date.fromisoformat(s[:10])
    t = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
    return False, (t if t.tzinfo else t.replace(tzinfo=timezone.utc))


def on_or_after(at, start) -> bool:
    """Is `at` (the request's own time) on or after `start` (e.g. config["change_effective_from"])? A missing start
    (None or "") means no change applies: False. When either side is a bare "YYYY-MM-DD" the days are compared, so a
    request made on the change day counts as after; two full timestamps compare exactly."""
    if start is None or str(start).strip() == "":
        return False
    a_bare, a = _moment(at)
    s_bare, s = _moment(start)
    if a_bare or s_bare:
        a = a if a_bare else a.date()
        s = s if s_bare else s.date()
    return a >= s
