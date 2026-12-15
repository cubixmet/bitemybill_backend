"""Clocking in and out, where it was done, and what it means for pay."""

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.staff.advances import lock_staff
from apps.staff.models import Attendance, ClockPunch, DailyWageSettlement
from apps.staff.services import generate_daily_wages, haversine_m

Mark = Attendance.Mark
# Longer than this is a forgotten clock-out, not a shift.
LONGEST_SHIFT = timedelta(hours=20)


def needs_location(restaurant) -> bool:
    settings = getattr(restaurant, "settings", None)
    return bool(settings and (settings.clock_needs_location or settings.require_location_login))


def read_point(restaurant, data) -> dict:
    """The place from the phone or till, and how far it is from the restaurant.

    Refuses a place outside the allowed distance when the restaurant asks for it.
    """
    settings = getattr(restaurant, "settings", None)
    required = needs_location(restaurant)
    nowhere = {"latitude": None, "longitude": None, "distance_m": None}
    if data.get("latitude") in (None, "") or data.get("longitude") in (None, ""):
        if required:
            raise ValidationError({"detail": "Location required. Switch on location for this site and try again"})
        return nowhere
    try:
        place = [Decimal(str(data[name])).quantize(Decimal("0.000001")) for name in ("latitude", "longitude")]
    except InvalidOperation as exc:
        raise ValidationError({"detail": "The location was not understood"}) from exc
    if abs(place[0]) > 90 or abs(place[1]) > 180:
        raise ValidationError({"detail": "The location was not understood"})
    if not settings or settings.latitude is None or settings.longitude is None:
        if required:
            raise ValidationError({"detail": "Restaurant location is not configured. Add it in Settings"})
        return {"latitude": place[0], "longitude": place[1], "distance_m": None}
    distance = Decimal(str(round(haversine_m(*map(float, (*place, settings.latitude, settings.longitude))), 2)))
    if required and distance > settings.login_radius_m:
        away = f"{distance / 1000:.1f} km" if distance >= 1000 else f"{distance:.0f} m"
        raise PermissionDenied(f"You are {away} from the restaurant. Clock in or out within {settings.login_radius_m} m")
    return {"latitude": place[0], "longitude": place[1], "distance_m": distance}


def open_punch(staff):
    """The shift this person is in now."""
    return (
        ClockPunch.objects.filter(
            attendance__staff=staff, out_at__isnull=True, in_at__gte=timezone.now() - LONGEST_SHIFT
        )
        .select_related("attendance")
        .order_by("-in_at")
        .first()
    )


def _adopt_old_record(staff):
    """Someone who checked in before shifts were kept has only the time on the day's record."""
    record = (
        Attendance.objects.filter(
            staff=staff, check_in_at__gte=timezone.now() - LONGEST_SHIFT, check_out_at__isnull=True, punches__isnull=True
        )
        .order_by("-check_in_at")
        .first()
    )
    if record is None:
        return None
    return ClockPunch.objects.create(
        restaurant_id=staff.restaurant_id,
        attendance=record,
        in_at=record.check_in_at,
        in_latitude=record.latitude,
        in_longitude=record.longitude,
        in_distance_m=record.distance_m,
    )


@transaction.atomic
def clock_in(staff, point, *, by=None, day=None, mark=None, note="") -> Attendance:
    """Start a shift. `by` is the person who does it for someone else."""
    lock_staff(staff)
    if not staff.is_active or staff.deleted_at:
        raise ValidationError({"detail": f"{staff.name} is not on the staff list any more"})
    now, today = timezone.now(), timezone.localdate()
    day = day or today
    if day > today:
        raise ValidationError({"detail": "That day has not come yet"})
    record, made = Attendance.objects.get_or_create(
        restaurant_id=staff.restaurant_id, staff=staff, date=day, defaults={"mark": mark or Mark.PRESENT, "note": note}
    )
    if not made:
        if by is None and record.mark_fixed and record.mark in (Mark.ABSENT, Mark.LEAVE):
            raise ValidationError({"detail": f"You are marked {record.get_mark_display().lower()} today. Ask a manager to change it"})
        if mark or record.mark in (Mark.ABSENT, Mark.LEAVE):
            record.mark, record.mark_fixed = mark or Mark.PRESENT, False
    if day == today:
        running = open_punch(staff) or _adopt_old_record(staff)
        if running:
            since = timezone.localtime(running.in_at)
            raise ValidationError({"detail": f"{staff.name} is already clocked in since {since:%I:%M %p}"})
        ClockPunch.objects.create(
            restaurant_id=staff.restaurant_id,
            attendance=record,
            in_at=now,
            in_latitude=point["latitude"],
            in_longitude=point["longitude"],
            in_distance_m=point["distance_m"],
            by=by,
        )
        if record.check_in_at is None:
            record.check_in_at = now
            record.latitude, record.longitude, record.distance_m = point["latitude"], point["longitude"], point["distance_m"]
        record.check_out_at = None
    record.save()
    update_pay(record)
    return record


@transaction.atomic
def clock_out(staff, point, *, by=None) -> Attendance:
    lock_staff(staff)
    punch = open_punch(staff) or _adopt_old_record(staff)
    if punch is None:
        raise ValidationError({"detail": f"{staff.name} is not clocked in"})
    now = timezone.now()
    punch.out_at = now
    punch.out_latitude, punch.out_longitude, punch.out_distance_m = point["latitude"], point["longitude"], point["distance_m"]
    punch.by = by or punch.by
    punch.save()
    record = punch.attendance
    record.check_out_at = now
    record.save(update_fields=["check_out_at", "updated_at"])
    _mark_from_hours(record)
    update_pay(record)
    return record


@transaction.atomic
def set_times(record, start, end, *, reason, by) -> Attendance:
    """A manager corrects a day, for example when someone forgot to clock out."""
    lock_staff(record.staff)
    if not (reason or "").strip():
        raise ValidationError({"reason": "Say why the times are changed"})
    if end and end <= start:
        raise ValidationError({"detail": "The end must be after the start"})
    if max(start, end or start) > timezone.now() + timedelta(minutes=1):
        raise ValidationError({"detail": "The time has not come yet"})
    if end and end - start > timedelta(hours=24):
        raise ValidationError({"detail": "A shift cannot be longer than a day"})
    if timezone.localdate(start) != record.date:
        raise ValidationError({"detail": "The start must be on the same day"})
    record.punches.all().delete()
    ClockPunch.objects.create(
        restaurant_id=record.restaurant_id, attendance=record, in_at=start, out_at=end, by=by, note=reason.strip()[:255]
    )
    record.check_in_at, record.check_out_at = start, end
    record.latitude = record.longitude = record.distance_m = None
    if record.mark in (Mark.ABSENT, Mark.LEAVE):
        record.mark, record.mark_fixed = Mark.PRESENT, False
    record.save()
    getattr(record, "_prefetched_objects_cache", {}).pop("punches", None)
    _mark_from_hours(record)
    update_pay(record)
    return record


@transaction.atomic
def fix_mark(record):
    """A manager chose the mark. Pay follows it."""
    record.mark_fixed = True
    record.save(update_fields=["mark_fixed", "updated_at"])
    update_pay(record)


def _mark_from_hours(record):
    """A short day is half a day, when the restaurant says how short."""
    settings = getattr(record.restaurant, "settings", None)
    least = settings.half_day_under_hours if settings else 0
    hours = record.hours
    if record.mark_fixed or not least or hours is None or record.mark in (Mark.ABSENT, Mark.LEAVE):
        return
    mark = Mark.HALF_DAY if hours < least else Mark.PRESENT if record.mark == Mark.HALF_DAY else record.mark
    if mark != record.mark:
        record.mark = mark
        record.save(update_fields=["mark", "updated_at"])


def update_pay(record):
    """Daily and hourly pay follow the day's record until the wage is approved."""
    if record.staff.wage_type in ("daily", "hourly"):
        generate_daily_wages(restaurant=record.restaurant, day=record.date, staff_ids=[record.staff_id])


def pay_is_settled(record) -> bool:
    """The day's wage is approved already, so a change of times did not change it."""
    return DailyWageSettlement.objects.filter(staff=record.staff, date=record.date, approved=True).exists()
