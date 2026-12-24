from calendar import monthrange
from datetime import time

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel


def todo_image_upload_to(instance, filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    return f"todos/{instance.restaurant_id}/{instance.id}.{ext}"


class Routine(RestaurantOwnedModel):
    """Work that comes back every day, week or month. Each time it is due it makes a Todo."""

    class Frequency(models.TextChoices):
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"
        MONTHLY = "monthly", "Monthly"

    title = models.CharField(max_length=200)
    notes = models.TextField(blank=True)
    priority = models.CharField(max_length=16, default="normal")
    frequency = models.CharField(max_length=8, choices=Frequency.choices)
    # Weekly: the days, Monday is 0. Monthly: the day, or the last one in a shorter month.
    weekdays = models.JSONField(default=list, blank=True)
    month_day = models.PositiveSmallIntegerField(default=1)
    due_time = models.TimeField(default=time(22, 0))
    # Empty: anyone on duty can do it.
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    starts_on = models.DateField(default=timezone.localdate)
    ends_on = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    # The last day whose task was made, so none is made twice or left out.
    made_until = models.DateField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["frequency", "due_time", "title"]

    def __str__(self):
        return self.title

    def falls_on(self, day) -> bool:
        if day < self.starts_on or (self.ends_on and day > self.ends_on):
            return False
        if self.frequency == self.Frequency.WEEKLY:
            return day.weekday() in self.weekdays
        if self.frequency == self.Frequency.MONTHLY:
            return day.day == min(self.month_day, monthrange(day.year, day.month)[1])
        return True


class Todo(RestaurantOwnedModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        DONE = "done", "Done"
        CANCELLED = "cancelled", "Cancelled"

    class Priority(models.TextChoices):
        LOW = "low", "Low"
        NORMAL = "normal", "Normal"
        HIGH = "high", "High"
        URGENT = "urgent", "Urgent"

    title = models.CharField(max_length=200)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    priority = models.CharField(max_length=16, choices=Priority.choices, default=Priority.NORMAL)
    due_at = models.DateTimeField(null=True, blank=True)
    """When the task is due."""
    remind_at = models.DateTimeField(null=True, blank=True)
    """Local client alarm time — devices schedule OS notifications; no push provider."""
    alarm_enabled = models.BooleanField(default=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Set when a routine made this task, with the day it is for.
    routine = models.ForeignKey(Routine, null=True, blank=True, on_delete=models.CASCADE, related_name="tasks")
    routine_day = models.DateField(null=True, blank=True)
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_todos",
    )
    image = models.ImageField(upload_to=todo_image_upload_to, blank=True, null=True)

    class Meta:
        ordering = ["status", "due_at", "-created_at"]
        indexes = [
            models.Index(fields=["restaurant", "status"]),
            models.Index(fields=["restaurant", "remind_at"]),
            models.Index(fields=["restaurant", "assigned_to"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["routine", "routine_day"],
                condition=models.Q(routine__isnull=False),
                name="routine_task_once_a_day",
            )
        ]

    def __str__(self):
        return self.title
