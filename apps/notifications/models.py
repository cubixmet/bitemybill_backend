from django.conf import settings
from django.db import models

from apps.common.models import TimeStampedModel


class Notification(TimeStampedModel):
    """One alert. Without a user it is for every staff member whose role covers its kind."""

    restaurant = models.ForeignKey(
        "restaurants.Restaurant", null=True, blank=True, on_delete=models.CASCADE, related_name="notifications"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="notifications"
    )
    title = models.CharField(max_length=160)
    body = models.TextField(blank=True)
    kind = models.CharField(max_length=40, default="info")
    link = models.CharField(max_length=255, blank=True)  # the page to open, such as /dashboard/orders
    # The same event never makes a second alert.
    key = models.CharField(max_length=160, null=True, blank=True)
    # Read by everyone. New alerts are marked for each person in `read_by`.
    is_read = models.BooleanField(default=False)
    read_by = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="read_notifications")
    pushed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["restaurant", "-created_at"]),
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["created_at"], condition=models.Q(pushed_at=None), name="notification_to_push"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "key"], condition=models.Q(key__isnull=False), name="one_alert_per_event"
            )
        ]


class PushDevice(TimeStampedModel):
    """A browser or phone that agreed to receive alerts."""

    class App(models.TextChoices):
        STAFF = "staff", "Staff"
        CUSTOMER = "customer", "Customer"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="push_devices")
    app = models.CharField(max_length=10, choices=App.choices)
    # Customers only: the restaurant whose app they allowed. Staff get alerts for every place they work in.
    restaurant = models.ForeignKey(
        "restaurants.Restaurant", null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    endpoint = models.URLField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=120)
    auth = models.CharField(max_length=40)
    label = models.CharField(max_length=80, blank=True)  # "Chrome on Android"
    last_sent_at = models.DateTimeField(null=True, blank=True)


class AlertChoice(TimeStampedModel):
    """The kinds of alert a person does not want on their phone. They still see them in the list."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="alert_choices")
    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, related_name="+")
    muted = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "restaurant"], name="one_alert_choice_each")]
