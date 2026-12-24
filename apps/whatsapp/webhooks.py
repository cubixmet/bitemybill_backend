"""What Meta sends us: one address for all restaurants.

The request is checked, saved and answered at once, and handled afterwards. Meta repeats what was not
answered for 7 days, so the same body can come twice.
"""

import hashlib
import hmac
import json
import logging
import re
from datetime import UTC, datetime

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.http import HttpResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from apps.notifications.services import notify
from apps.whatsapp.models import Connection, WebhookEvent
from apps.whatsapp.services import clear

log = logging.getLogger(__name__)
# Meta sends up to 3 MB, more than Django's usual limit, so the body is read here by hand.
LARGEST = 4 * 1024 * 1024
KEEP = timezone.timedelta(days=8)
MOST_TRIES = 10


@method_decorator(csrf_exempt, name="dispatch")
class WebhookView(View):
    def get(self, request):
        """Meta checks the address when it is entered in the app's settings."""
        wanted, given = settings.WHATSAPP_VERIFY_TOKEN, request.GET.get("hub.verify_token", "")
        right = bool(wanted) and hmac.compare_digest(wanted.encode(), given.encode())
        if not right or request.GET.get("hub.mode") != "subscribe":
            return HttpResponse(status=403)
        return HttpResponse(request.GET.get("hub.challenge", ""), content_type="text/plain")

    def post(self, request):
        secret, signature = settings.WHATSAPP_APP_SECRET, request.headers.get("X-Hub-Signature-256", "")
        # Fail closed: without a secret nothing can be checked, so nothing is accepted.
        if not secret:
            log.warning("WhatsApp webhook refused: WHATSAPP_APP_SECRET is not set")
            return HttpResponse(status=503)
        if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
            return HttpResponse(status=403)
        raw = request.read(LARGEST + 1)
        if len(raw) > LARGEST:
            return HttpResponse(status=413)
        expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(f"sha256={expected}", signature):
            return HttpResponse(status=403)
        try:
            body = raw.decode()
            data = json.loads(body)
        except ValueError:
            return HttpResponse(status=400)
        if not isinstance(data, dict) or data.get("object") != "whatsapp_business_account":
            return HttpResponse(status=200)
        event, _ = WebhookEvent.objects.get_or_create(digest=hashlib.sha256(raw).hexdigest(), defaults={"body": body})
        if event.done_at is None:
            _soon(event.pk)
        return HttpResponse(status=200)


def _soon(pk):
    from apps.whatsapp.tasks import handle_event

    try:
        handle_event.apply_async((str(pk),), retry=False)
    except Exception as exc:
        # It is saved, and the sweep every few minutes picks it up.
        log.warning("Could not queue WhatsApp event %s: %s", pk, type(exc).__name__)


def handle(pk) -> bool:
    """Work through one saved request. True when it is done."""
    try:
        with transaction.atomic():
            event = WebhookEvent.objects.select_for_update(skip_locked=True).filter(pk=pk, done_at=None).first()
            if event is None:
                return False
            for entry in _dicts(json.loads(event.body).get("entry")):
                for change in _dicts(entry.get("changes")):
                    value = change.get("value")
                    _apply(change.get("field"), value if isinstance(value, dict) else {}, entry)
            # The body can hold what a guest wrote. Once handled, nobody needs it here.
            event.body, event.done_at, event.error = "", timezone.now(), ""
            event.save(update_fields=["body", "done_at", "error", "updated_at"])
        return True
    except Exception as exc:
        log.exception("WhatsApp event %s failed", pk)
        WebhookEvent.objects.filter(pk=pk).update(tries=F("tries") + 1, error=type(exc).__name__)
        return False


def sweep() -> int:
    """Try again what failed or was never queued, and forget what is old."""
    now = timezone.now()
    WebhookEvent.objects.filter(created_at__lt=now - KEEP).delete()
    waiting = WebhookEvent.objects.filter(
        done_at=None, tries__lt=MOST_TRIES, created_at__lt=now - timezone.timedelta(minutes=1)
    )
    return sum(handle(pk) for pk in waiting.order_by("created_at").values_list("pk", flat=True)[:500])


def _dicts(value) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _digits(text) -> str:
    return re.sub(r"\D", "", str(text or ""))


def _apply(field, value, entry):
    """Only Meta's own ids decide which restaurant this is about. Unknown ones are dropped."""
    if field == "messages":
        meta = value.get("metadata")
        number = str((meta if isinstance(meta, dict) else {}).get("phone_number_id") or "")
        # Messages are not kept yet. This shows the owner that they arrive.
        found = number and Connection.objects.filter(phone_number_id=number).update(last_event_at=timezone.now())
        if not found:
            log.info("WhatsApp message for a number nobody has connected")
    elif field == "account_update":
        account = str(entry.get("id") or "")
        info = value.get("waba_info")
        info = info if isinstance(info, dict) else {}
        event = value.get("event")
        if event in ("PARTNER_REMOVED", "PARTNER_APP_UNINSTALLED", "PARTNER_APP_INSTALLED", "PARTNER_ADDED"):
            # These arrive under our own business, and name the restaurant's account inside.
            account = str(info.get("waba_id") or account)
        if event == "PARTNER_APP_UNINSTALLED" and str(info.get("partner_app_id") or "") not in ("", settings.WHATSAPP_APP_ID):
            return
        for conn in Connection.objects.select_for_update().filter(account_id=account).exclude(account_id=""):
            _account_event(conn, event, value, _when(entry.get("time")))


def _when(seconds):
    try:
        return datetime.fromtimestamp(int(seconds), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return timezone.now()


GONE = {
    "PARTNER_REMOVED": "Our access was removed in Meta's settings. Connect again to use WhatsApp",
    "PARTNER_APP_UNINSTALLED": "Our access was removed in Meta's settings. Connect again to use WhatsApp",
    "ACCOUNT_DELETED": "This WhatsApp account was deleted at Meta. Connect another one",
}
WARNED = {
    "ACCOUNT_OFFBOARDED": "Meta disconnected this number because it was registered again or moved to another phone",
    "ACCOUNT_RESTRICTION": "Meta has restricted this WhatsApp account. Open WhatsApp Manager to see why",
    "ACCOUNT_VIOLATION": "Meta says this account broke a WhatsApp rule. Open WhatsApp Manager to see which",
}
BANS = {
    "DISABLE": "Meta has switched off this WhatsApp account. Open WhatsApp Manager to ask for a review",
    "SCHEDULE_FOR_DISABLE": "Meta plans to switch off this WhatsApp account. Open WhatsApp Manager to ask for a review",
}


def _account_event(conn, event, value, when):
    # An old event can arrive days late. It must not break a number that was connected since.
    if conn.connected_at and when < conn.connected_at.replace(microsecond=0):
        return
    about = _digits(value.get("phone_number"))
    if about and about != _digits(conn.number):
        return
    if event in GONE:
        clear(conn, GONE[event])
        _tell(conn, GONE[event])
        return
    ban = value.get("ban_info")
    state = ban.get("waba_ban_state") if event == "DISABLED_UPDATE" and isinstance(ban, dict) else ""
    problem = WARNED.get(event) or BANS.get(state)
    if problem:
        conn.status, conn.problem = Connection.ATTENTION, problem
        conn.save(update_fields=["status", "problem", "updated_at"])
        _tell(conn, problem)
    elif state == "REINSTATE" or event == "ACCOUNT_RECONNECTED":
        done = conn.subscribed and conn.registered
        conn.status, conn.problem = (Connection.CONNECTED, "") if done else (conn.status, conn.problem)
        conn.save(update_fields=["status", "problem", "updated_at"])


def _tell(conn, problem):
    notify(conn.restaurant, "whatsapp", "WhatsApp needs your attention", problem)
