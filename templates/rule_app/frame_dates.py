"""Fixed frame file: date arithmetic for rules, shared by the app and the examiner's checks.

Neither the builder nor the examiner does month or day arithmetic freehand. Conventions (unless the mold's
parameters say otherwise, e.g. "boundary_inclusive": true):
  - "within the first N months of <start>"  <=>  at <  add_months(start, N)    (exactly N months later is NOT within)
  - "after N months" / "N months or more"   <=>  at >= add_months(start, N)
  - "within N days of <start>"              <=>  at <= start + N days        (day N is still within)
  - add_months clamps to the month's last day (Jan 31 + 1 month = Feb 28/29).
Dates are "YYYY-MM-DD" strings (a longer ISO timestamp is cut to its date).
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta


def d(x) -> date:
    if isinstance(x, date):
        return x
    return date.fromisoformat(str(x)[:10])


def add_months(start, n: int) -> date:
    s = d(start)
    m = s.month - 1 + n
    y, m = s.year + m // 12, m % 12 + 1
    return date(y, m, min(s.day, calendar.monthrange(y, m)[1]))


def add_days(start, n: int) -> date:
    return d(start) + timedelta(days=n)


def iso(x) -> str:
    return d(x).isoformat()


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
    """Is `at` within the first n months after `start`? Exactly n months later counts only if inclusive."""
    limit = add_months(start, n)
    return d(at) <= limit if inclusive else d(at) < limit


def within_days(start, at, n: int, inclusive: bool = True) -> bool:
    """Is `at` within n days after `start`? Day n counts unless inclusive is False."""
    k = days_between(start, at)
    return 0 <= k <= n if inclusive else 0 <= k < n
