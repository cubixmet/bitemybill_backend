"""Daily, weekly and monthly work. Each day a routine is due it makes one task, which stays as its history."""

from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.todos.models import Routine, Todo

# After a long break only the last weeks are filled in.
MOST_DAYS = 45


def make_due(restaurant, today=None):
    """Make the tasks that are due up to today. Safe to call at any time, and by two people at once."""
    today = today or timezone.localdate()
    waiting = Routine.objects.filter(restaurant=restaurant, is_active=True, deleted_at=None).filter(
        Q(made_until=None) | Q(made_until__lt=today)
    )
    if not waiting.exists():
        return
    with transaction.atomic():
        for routine in waiting.select_for_update(of=("self",)):
            start = routine.made_until + timedelta(days=1) if routine.made_until else routine.starts_on
            day = max(start, today - timedelta(days=MOST_DAYS))
            tasks = []
            while day <= today:
                if routine.falls_on(day):
                    tasks.append(_task(routine, day))
                day += timedelta(days=1)
            Todo.objects.bulk_create(tasks, ignore_conflicts=True)
            routine.made_until = today
            routine.save(update_fields=["made_until", "updated_at"])


def _task(routine, day) -> Todo:
    return Todo(
        restaurant_id=routine.restaurant_id,
        created_by_id=routine.created_by_id,
        routine=routine,
        routine_day=day,
        title=routine.title,
        notes=routine.notes,
        priority=routine.priority,
        assigned_to_id=routine.assigned_to_id,
        due_at=timezone.make_aware(datetime.combine(day, routine.due_time)),
        alarm_enabled=False,
    )


@transaction.atomic
def follow_change(routine):
    """An edited routine changes today's task too, unless it is done. Earlier days stay as they were."""
    today = timezone.localdate()
    tasks = Todo.objects.filter(routine=routine, routine_day__gte=today, status=Todo.Status.OPEN)
    if not routine.is_active or routine.deleted_at or not routine.falls_on(today):
        tasks.delete()
        # So that switching it on again today brings the task back.
        Routine.objects.filter(pk=routine.pk, made_until__gte=today).update(made_until=today - timedelta(days=1))
        return
    fresh = _task(routine, today)
    names = ("title", "notes", "priority", "assigned_to_id", "due_at")
    tasks.update(**{name: getattr(fresh, name) for name in names})
    if not Todo.objects.filter(routine=routine, routine_day=today).exists():
        Todo.objects.bulk_create([fresh], ignore_conflicts=True)
        Routine.objects.filter(pk=routine.pk).update(made_until=today)


def progress(restaurant, start, end) -> dict:
    """How much of the work was done, in time or late, for each routine and each person."""
    now = timezone.now()
    tasks = (
        Todo.objects.filter(restaurant=restaurant, routine__isnull=False, routine_day__range=(start, end))
        .exclude(status=Todo.Status.CANCELLED)
        .select_related("routine", "completed_by", "assigned_to")
        .order_by("routine_day")
    )
    blank = {"due": 0, "done": 0, "late": 0, "overdue": 0, "pending": 0}
    total, routines, people, frequencies, days = dict(blank), {}, {}, {}, {}
    for task in tasks:
        if task.status == Todo.Status.DONE:
            states = ["done"] + (["late"] if task.completed_at and task.completed_at > task.due_at else [])
        else:
            states = ["overdue" if task.due_at < now else "pending"]
        person = task.completed_by or task.assigned_to
        groups = [
            total,
            routines.setdefault(
                task.routine_id, {"id": str(task.routine_id), "title": task.routine.title, "frequency": task.routine.frequency, **blank}
            ),
            people.setdefault(person.pk if person else None, {"name": person.name if person else "Anyone", **blank}),
            frequencies.setdefault(task.routine.frequency, {"frequency": task.routine.frequency, **blank}),
            days.setdefault(task.routine_day, {"date": task.routine_day, **blank}),
        ]
        for group in groups:
            for name in ["due", *states]:
                group[name] += 1
    for group in [total, *routines.values(), *people.values(), *frequencies.values()]:
        group["percent"] = round(group["done"] * 100 / group["due"]) if group["due"] else None
    return {
        "from": start,
        "to": end,
        "total": total,
        "routines": sorted(routines.values(), key=lambda row: (row["percent"], row["title"])),
        "people": sorted(people.values(), key=lambda row: row["name"]),
        "frequencies": list(frequencies.values()),
        "days": list(days.values()),
    }
