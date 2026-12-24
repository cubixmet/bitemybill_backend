"""Splits a period into days, months or years, so every report uses the same columns."""

from datetime import date, timedelta

from django.db.models.functions import TruncDate, TruncMonth, TruncWeek, TruncYear
from rest_framework.exceptions import ValidationError

from apps.expenses.bills import add_months

_TRUNC = {"day": TruncDate, "week": TruncWeek, "month": TruncMonth, "year": TruncYear}
_MOST = 400


def choose_step(start: date, end: date, asked: str = "") -> str:
    if asked and asked not in _TRUNC:
        raise ValidationError({"by": "Choose day, week, month or year"})
    days = (end - start).days + 1
    step = asked or ("day" if days <= 45 else "month" if days <= 1100 else "year")
    if step == "day" and days > _MOST:
        raise ValidationError({"by": "Choose a shorter period to see each day"})
    return step


def first_day(day: date, step: str) -> date:
    return {"day": day, "week": day - timedelta(days=day.weekday()), "month": day.replace(day=1), "year": day.replace(month=1, day=1)}[step]


def buckets(start: date, end: date, step: str) -> list[date]:
    days, day = [], first_day(start, step)
    while day <= end:
        days.append(day)
        length = {"day": 1, "week": 7}.get(step)
        day = day + timedelta(days=length) if length else add_months(day, 1 if step == "month" else 12)
    return days


def bucket_of(field: str, step: str):
    """A database expression. `first_day` of its result is the bucket."""
    return _TRUNC[step](field)


def as_day(value) -> date:
    return value.date() if hasattr(value, "date") else value


def previous(start: date, end: date) -> tuple[date, date]:
    """The same number of days just before. A whole month is compared with the month before it."""
    if start.day == 1 and end == add_months(start, 1) - timedelta(days=1):
        return add_months(start, -1), start - timedelta(days=1)
    return start - (end - start) - timedelta(days=1), start - timedelta(days=1)
