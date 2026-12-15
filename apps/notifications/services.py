"""Make alerts. Every part of the app calls `notify`, and it decides who hears about it and how."""

import logging
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.db import close_old_connections, transaction

from apps.common.realtime import publish_on_commit
from apps.notifications.kinds import CUSTOMER, STAFF
from apps.notifications.models import Notification

log = logging.getLogger(__name__)
_senders = ThreadPoolExecutor(max_workers=4, thread_name_prefix="push")


def notify(restaurant, kind, title, body="", *, key=None, link="", user=None) -> Notification | None:
    """Tell the staff, or one person. With a `key`, the same event is told only once.

    Returns None when this event was told before.
    """
    known = (CUSTOMER if user else STAFF)[kind]
    values = {"title": title[:160], "body": body, "kind": kind, "link": link or known.link, "user": user}
    if key:
        found, made = Notification.objects.get_or_create(restaurant=restaurant, key=key[:160], defaults=values)
        if not made:
            return None
    else:
        found = Notification.objects.create(restaurant=restaurant, **values)
    if user is None:
        publish_on_commit(f"restaurant_{restaurant.pk}", "notification.created", {"id": str(found.pk)})
    # A saved order must never wait for, or fail because of, a push service.
    transaction.on_commit(lambda: _send_soon(found.pk), robust=True)
    return found


def _send_soon(pk):
    if settings.PUSH_ENABLED:
        _senders.submit(_send, pk)


def _send(pk):
    from apps.notifications.push import deliver

    close_old_connections()
    try:
        deliver(pk)
    except Exception:
        log.exception("Could not push alert %s", pk)
    finally:
        close_old_connections()
