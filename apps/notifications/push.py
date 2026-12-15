"""Send an alert to the devices of the people it is for."""

import json
import logging
from datetime import timedelta

import requests
from django.utils import timezone

from apps.notifications import webpush
from apps.notifications.kinds import STAFF, staff_kinds
from apps.notifications.models import AlertChoice, Notification, PushDevice

log = logging.getLogger(__name__)
URGENT = {"print_failed", "new_order", "order_cancelled", "bill_requested", "order_update"}


def people_for(alert) -> list:
    """User ids that want this alert on their devices."""
    muted = {
        choice.user_id
        for choice in AlertChoice.objects.filter(restaurant=alert.restaurant_id)
        if alert.kind in choice.muted
    }
    if alert.user_id:
        return [] if alert.user_id in muted else [alert.user_id]
    members = alert.restaurant.memberships.filter(is_active=True, user__is_active=True).select_related("role")
    return [m.user_id for m in members if m.user_id not in muted and alert.kind in staff_kinds(m)]


def devices_for(alert):
    devices = PushDevice.objects.filter(user__in=people_for(alert))
    if alert.user_id and alert.kind not in STAFF:
        return devices.filter(app=PushDevice.App.CUSTOMER, restaurant=alert.restaurant_id)
    return devices.filter(app=PushDevice.App.STAFF)


def deliver(pk) -> int:
    """Push one alert, once. Returns how many devices took it."""
    # Whoever sets this first sends it, so two workers never send the same alert twice.
    if not Notification.objects.filter(pk=pk, pushed_at=None).update(pushed_at=timezone.now()):
        return 0
    alert = Notification.objects.select_related("restaurant").get(pk=pk)
    if alert.restaurant is None:
        return 0
    return sum(send_to(device, alert) for device in devices_for(alert))


def send_to(device, alert) -> bool:
    message = {
        "id": str(alert.pk),
        "title": alert.title,
        "body": alert.body[:300],
        "link": alert.link,
        "tag": alert.kind if alert.kind not in URGENT else str(alert.pk),
        "restaurant": str(alert.restaurant_id),
        "from": alert.restaurant.name,
    }
    text = json.dumps(message, ensure_ascii=False).encode()
    try:
        status = webpush.send(device.endpoint, device.p256dh, device.auth, text, urgent=alert.kind in URGENT)
    except (requests.RequestException, ValueError):
        log.warning("Push service did not answer for device %s", device.pk)
        return False
    if status in (404, 410):
        device.delete()  # the person turned alerts off, or removed the app
        return False
    if status >= 400:
        log.warning("Push service refused device %s with %s", device.pk, status)
        return False
    PushDevice.objects.filter(pk=device.pk).update(last_sent_at=timezone.now())
    return True


def deliver_waiting() -> int:
    """Alerts whose sending was cut off, for example by a restart."""
    now = timezone.now()
    waiting = Notification.objects.filter(
        pushed_at=None, created_at__gt=now - timedelta(hours=2), created_at__lt=now - timedelta(minutes=1)
    )
    return sum(deliver(pk) for pk in list(waiting.values_list("pk", flat=True)))
