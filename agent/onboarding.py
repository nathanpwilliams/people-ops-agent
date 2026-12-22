"""The standard onboarding checklist from the handbook, as data.

Handbook Onboarding §6 lists the standard checklist every manager uses, and §1, §3 and §5
give the deadlines. The offsets below encode those deadlines relative to the new hire's
start date, so a generated checklist and the handbook cannot drift apart silently.

Business-day offsets skip weekends and company days off: the 11 paid holidays of
Holidays §1, computed by rule for any year and moved to their observed date per §2
(Saturday -> preceding Friday, Sunday -> following Monday, so a Saturday New Year's Day
is observed on Dec 31 of the previous year), plus the Dec 26-31 winter closure of §5.
The floating holiday (§3) is personal, not company-wide, so it is not skipped.
Calendar-day offsets count every day and are unaffected.
"""
from __future__ import annotations

from datetime import date, timedelta

# (task, owner, offset, unit) -- offset is relative to the start date.
# "business" counts Mon-Fri minus company days off; "calendar" counts every day.
STANDARD_TASKS = (
    ("New-hire paperwork complete", "People Ops", -3, "business"),   # §1 before first day
    ("Laptop shipped", "IT", -1, "business"),                        # §1 arrives before start
    ("Accounts created", "IT", 0, "calendar"),                       # §2 day one
    ("Buddy assigned", "Manager", 0, "calendar"),                    # §1, §4
    ("First-week schedule sent", "Manager", 0, "calendar"),          # §1
    ("30-60-90 plan agreed", "Manager", 5, "business"),              # §3 first week
    ("Required training complete", "Employee", 10, "business"),      # §3, §6 10 business days
    ("Benefits enrolled", "Employee", 30, "calendar"),               # §6 within 30 days
    ("90-day check-in scheduled", "Manager", 90, "calendar"),        # §5
)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th `weekday` (Mon=0) of a month; n=-1 means the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    """Holidays §2: Saturday -> preceding Friday, Sunday -> following Monday."""
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def company_holidays(year: int) -> set[date]:
    """Observed dates of the 11 paid holidays of Holidays §1 for `year`.

    An observed date can fall in the previous year: a Saturday New Year's Day is
    observed on Dec 31 of `year - 1`.
    """
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    actual = [
        date(year, 1, 1),                 # New Year's Day
        _nth_weekday(year, 1, 0, 3),      # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),      # Presidents' Day
        _nth_weekday(year, 5, 0, -1),     # Memorial Day
        date(year, 6, 19),                # Juneteenth
        date(year, 7, 4),                 # Independence Day
        _nth_weekday(year, 9, 0, 1),      # Labor Day
        thanksgiving,                     # Thanksgiving Day
        thanksgiving + timedelta(days=1), # Day after Thanksgiving
        date(year, 12, 24),               # Christmas Eve
        date(year, 12, 25),               # Christmas Day
    ]
    return {_observed(d) for d in actual}


def is_company_day_off(day: date) -> bool:
    """A paid holiday (§1, as observed per §2) or a winter closure day (§5)."""
    if day.month == 12 and day.day >= 26:
        return True
    # Next year's set catches a Saturday New Year's Day observed on Dec 31.
    return day in company_holidays(day.year) or day in company_holidays(day.year + 1)


def add_business_days(start: date, n: int) -> date:
    """Move `n` business days from `start` (negative moves backwards).

    A business day is a weekday that is not a company day off (see is_company_day_off).
    """
    if n == 0:
        return start
    step = 1 if n > 0 else -1
    remaining = abs(n)
    current = start
    while remaining:
        current += timedelta(days=step)
        if current.weekday() < 5 and not is_company_day_off(current):
            remaining -= 1
    return current


def due_date(start: date, offset: int, unit: str) -> date:
    if unit == "business":
        return add_business_days(start, offset)
    if unit == "calendar":
        return start + timedelta(days=offset)
    raise ValueError(f"unknown offset unit {unit!r}")


def standard_checklist(start: date) -> list[dict]:
    """The standard tasks with concrete due dates, ordered by when they fall due."""
    tasks = [
        {
            "task": task,
            "owner": owner,
            "due_date": due_date(start, offset, unit).isoformat(),
            "status": "open",
        }
        for task, owner, offset, unit in STANDARD_TASKS
    ]
    return sorted(tasks, key=lambda t: (t["due_date"], t["task"]))
