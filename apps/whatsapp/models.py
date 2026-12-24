from django.conf import settings
from django.db import models

from apps.common.models import TimeStampedModel


class Connection(TimeStampedModel):
    """A restaurant's own WhatsApp number at Meta. Design and rules: docs/whatsapp-platform.md."""

    CONNECTING, CONNECTED, ATTENTION, DISCONNECTED = "connecting", "connected", "attention", "disconnected"
    STATUSES = [
        (CONNECTING, "Connecting"),
        (CONNECTED, "Connected"),
        (ATTENTION, "Needs attention"),
        (DISCONNECTED, "Not connected"),
    ]

    restaurant = models.OneToOneField("restaurants.Restaurant", on_delete=models.CASCADE, related_name="whatsapp")
    status = models.CharField(max_length=20, choices=STATUSES, default=DISCONNECTED)
    # What the owner has to know or do. A connected number can have one too, such as a limit. Never holds anything secret.
    problem = models.CharField(max_length=400, blank=True, default="")
    needs_pin = models.BooleanField(default=False)

    # The messaging account can hold several numbers, so branches of one business may share it.
    account_id = models.CharField(max_length=40, blank=True, default="", db_index=True)
    # Decides which restaurant a message belongs to. Two restaurants can never hold the same number.
    phone_number_id = models.CharField(max_length=40, null=True, blank=True, unique=True)
    number = models.CharField(max_length=40, blank=True, default="")
    name = models.CharField(max_length=160, blank=True, default="")
    quality = models.CharField(max_length=20, blank=True, default="")

    # Encrypted, see crypt.py. No API may return these.
    token = models.TextField(blank=True, default="")
    pin = models.TextField(blank=True, default="")

    subscribed = models.BooleanField(default=False)
    registered = models.BooleanField(default=False)
    connected_at = models.DateTimeField(null=True, blank=True)
    connected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    checked_at = models.DateTimeField(null=True, blank=True)
    last_event_at = models.DateTimeField(null=True, blank=True)

    # One sign-up in Meta's window: who began it and when. It works once.
    attempt = models.UUIDField(null=True, blank=True)
    attempt_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    attempt_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.restaurant_id} {self.status}"


class WebhookEvent(TimeStampedModel):
    """What Meta sent, kept until it is handled. After that only the hash stays, to know a repeat."""

    digest = models.CharField(max_length=64, unique=True)
    body = models.TextField(blank=True, default="")
    done_at = models.DateTimeField(null=True, blank=True)
    tries = models.PositiveSmallIntegerField(default=0)
    error = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        indexes = [models.Index(fields=["done_at", "created_at"])]
