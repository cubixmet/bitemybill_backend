"""Connecting a restaurant's number, checking it and letting it go."""

import logging
import secrets
from uuid import uuid4

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.whatsapp import crypt, graph
from apps.whatsapp.graph import MetaError
from apps.whatsapp.models import Connection

log = logging.getLogger(__name__)
# Meta's window may include making a business account and waiting for a code by phone.
ATTEMPT_LASTS = timezone.timedelta(hours=1)
TAKEN = "This number is connected to another restaurant. Disconnect it there first"
EMPTY = {
    "account_id": "", "phone_number_id": None, "number": "", "name": "", "quality": "", "token": "", "pin": "",
    "subscribed": False, "registered": False, "needs_pin": False, "connected_at": None, "connected_by": None,
    "checked_at": None, "last_event_at": None,
}  # fmt: skip


def is_ready() -> bool:
    """Whether Cubixmet's own keys are on this server."""
    given = settings.WHATSAPP_APP_ID and settings.WHATSAPP_APP_SECRET and settings.WHATSAPP_VERIFY_TOKEN
    return bool(given) and crypt.key_works()


def is_open_to(restaurant) -> bool:
    """Whether this restaurant may use WhatsApp. One that is connected can always check or leave."""
    if not is_ready():
        return False
    chosen = settings.WHATSAPP_RESTAURANTS
    if "all" in chosen or restaurant.slug.lower() in chosen:
        return True
    return Connection.objects.filter(restaurant=restaurant).exclude(token="").exists()


def begin(restaurant, user):
    """A value for one sign-up. It ties what comes back from Meta's window to this person and restaurant."""
    conn, _ = Connection.objects.get_or_create(restaurant=restaurant)
    if conn.status == Connection.CONNECTED:
        raise MetaError("WhatsApp is already connected. Disconnect it before you connect another number")
    attempt = uuid4()
    Connection.objects.filter(pk=conn.pk).update(attempt=attempt, attempt_by=user, attempt_at=timezone.now())
    return attempt


def connect(restaurant, user, attempt, code, account_id="", phone_number_id="") -> Connection:
    """The ids come from the browser. They only choose between what Meta says the token covers."""
    used = Connection.objects.filter(
        restaurant=restaurant, attempt=attempt, attempt_by=user, attempt_at__gte=timezone.now() - ATTEMPT_LASTS
    ).update(attempt=None, attempt_by=None, attempt_at=None)
    if not used:
        raise MetaError("This sign-up is too old or was already used. Connect again")

    token = graph.exchange(code)
    accounts = graph.accounts_of(token)
    if account_id and account_id not in accounts:
        raise MetaError("Meta did not give us access to that account. Connect again")
    account_id = account_id or accounts[0]
    numbers = graph.numbers_of(account_id, token)
    if phone_number_id:
        numbers = [row for row in numbers if str(row["id"]) == phone_number_id]
    if not numbers:
        raise MetaError("No phone number was added in Meta's window. Connect again and add your number")
    if len(numbers) > 1:
        raise MetaError("Your account has several numbers, and Meta did not say which one you chose. Connect again")
    row = numbers[0]
    if row.get("is_on_biz_app"):
        # These need their chats copied within a day, or Meta cuts them off. That is not built yet.
        raise MetaError("This number is used in the WhatsApp Business app. Use another number for now")

    old = Connection.objects.get(restaurant=restaurant)
    if old.token and old.account_id != account_id:
        _leave(old)
    values = {
        **EMPTY, **_shown(row), "status": Connection.CONNECTING, "problem": "", "account_id": account_id,
        "phone_number_id": str(row["id"]), "token": crypt.encrypt(token), "connected_at": timezone.now(),
        "connected_by": user, "updated_at": timezone.now(),
    }  # fmt: skip
    if old.phone_number_id == values["phone_number_id"]:
        values["pin"] = old.pin
    try:
        with transaction.atomic():
            Connection.objects.filter(pk=old.pk).update(**values)
    except IntegrityError:
        raise MetaError(TAKEN) from None
    # The code cannot be used again, so everything after this point can be repeated with `finish`.
    return finish(Connection.objects.get(pk=old.pk))


def finish(conn, pin="") -> Connection:
    """The steps after Meta's window. Each is done once, and the rest again until all of them worked."""
    try:
        token = crypt.decrypt(conn.token)
        row = graph.number(conn.phone_number_id, token)
        if not conn.subscribed:
            graph.subscribe(conn.account_id, token)
            _keep(conn, subscribed=True)
        if not conn.registered:
            if row.get("platform_type") != "CLOUD_API":
                pin = pin or (crypt.decrypt(conn.pin) if conn.pin else f"{secrets.randbelow(10**6):06d}")
                # Saved first: a PIN that Meta knows and we do not would lock the number.
                _keep(conn, pin=crypt.encrypt(pin))
                graph.register(conn.phone_number_id, token, pin)
            _keep(conn, registered=True)
        state, reason = graph.health(conn.phone_number_id, token)
    except crypt.CannotRead:
        _keep(conn, status=Connection.ATTENTION, problem="Our access to this number was lost. Connect it again")
    except MetaError as exc:
        wrong = exc.code == graph.WRONG_PIN
        problem = "This number already has a PIN. Enter it below to finish" if wrong else str(exc)
        # A busy moment at Meta says nothing about a number that works.
        busy = conn.status == Connection.CONNECTED and exc.code in (0, *graph.TEMPORARY)
        if busy:
            raise
        _keep(conn, status=Connection.ATTENTION, problem=problem, needs_pin=wrong, **({"pin": ""} if wrong else {}))
    else:
        blocked = state == "BLOCKED"
        reason = reason or ("Meta does not let this number send messages. Open WhatsApp Manager to see why" if blocked else "")
        status = Connection.ATTENTION if blocked else Connection.CONNECTED
        _keep(conn, **_shown(row), status=status, problem=reason, needs_pin=False, checked_at=timezone.now())
    conn.refresh_from_db()
    return conn


def disconnect(conn):
    """Meta is told when it answers, but our copy of the access always goes."""
    if conn.token:
        _leave(conn)
    clear(conn)


def clear(conn, problem=""):
    Connection.objects.filter(pk=conn.pk).update(
        **EMPTY, status=Connection.DISCONNECTED, problem=problem, updated_at=timezone.now()
    )
    conn.refresh_from_db()


def _leave(conn):
    """Stop Meta sending us this account's messages, unless another branch still uses the account."""
    if Connection.objects.filter(account_id=conn.account_id).exclude(pk=conn.pk).exists():
        return
    try:
        graph.unsubscribe(conn.account_id, crypt.decrypt(conn.token))
    except (MetaError, crypt.CannotRead):
        log.warning("Could not tell Meta that restaurant %s disconnected", conn.restaurant_id)


def _shown(row) -> dict:
    return {
        "number": str(row.get("display_phone_number") or "")[:40],
        "name": str(row.get("verified_name") or "")[:160],
        "quality": str(row.get("quality_rating") or "")[:20],
    }


def _keep(conn, **values):
    """Save, unless the number was disconnected or connected anew while we waited for Meta."""
    Connection.objects.filter(pk=conn.pk, token=conn.token).update(**values, updated_at=timezone.now())
