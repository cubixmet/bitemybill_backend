"""Every call to Meta's Graph API.

Some addresses carry a token or the app secret, so an address or an exception from `requests` is never
logged or shown: only Meta's own error text and code are.
"""

import hashlib
import hmac
import logging

import requests
from django.conf import settings

log = logging.getLogger(__name__)
PERMISSIONS = ("whatsapp_business_management", "whatsapp_business_messaging")
NUMBER_FIELDS = "id,display_phone_number,verified_name,quality_rating,platform_type,is_on_biz_app"
TEMPORARY = {1, 2, 4, 17, 80007, 130429, 133016}
WRONG_PIN = 133005


class MetaError(Exception):
    """`str()` of it is meant for the owner."""

    def __init__(self, message, code=0):
        super().__init__(message[:400])
        self.code = code


def _call(method, path, token="", *, params=None, json=None):
    params, headers = dict(params or {}), {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        if "|" not in token:
            params["appsecret_proof"] = hmac.new(
                settings.WHATSAPP_APP_SECRET.encode(), token.encode(), hashlib.sha256
            ).hexdigest()
    url = f"{settings.WHATSAPP_GRAPH_URL}/{settings.WHATSAPP_GRAPH_VERSION}/{path}"
    try:
        res = requests.request(
            method, url, params=params, json=json, headers=headers, timeout=(5, 20), allow_redirects=False
        )
    except requests.RequestException as exc:
        log.warning("Meta could not be reached: %s", type(exc).__name__)
        raise MetaError("Meta did not answer. Try again in a minute") from None
    try:
        data = res.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        log.warning("Meta sent no readable answer, status %s", res.status_code)
        raise MetaError("Meta did not answer properly. Try again in a minute")
    if res.status_code == 200 and "error" not in data:
        return data
    raise _error(data.get("error"), res.status_code)


def _error(found, status) -> MetaError:
    found = found if isinstance(found, dict) else {}
    code = found.get("code") if isinstance(found.get("code"), int) else 0
    log.warning("Meta refused: status %s code %s subcode %s trace %s", status, code, found.get("error_subcode"), found.get("fbtrace_id"))
    if code in TEMPORARY or status >= 500 or status == 429:
        text = "Meta is busy. Try again in a few minutes"
    elif code == 190:
        text = "Meta no longer accepts our access to this number. Connect it again"
    elif code in (10, 200):
        text = "Meta did not give every permission that is needed. Connect again and leave everything ticked"
    else:
        text = str(found.get("error_user_msg") or found.get("message") or "Meta refused this without a reason")
    return MetaError(text, code)


def exchange(code) -> str:
    """The code from Meta's window becomes the restaurant's token. A code works once, for about 30 seconds."""
    try:
        data = _call(
            "GET",
            "oauth/access_token",
            params={"client_id": settings.WHATSAPP_APP_ID, "client_secret": settings.WHATSAPP_APP_SECRET, "code": code},
        )
    except MetaError as exc:
        if exc.code == 100:
            raise MetaError("Meta's sign-up took too long. Connect again", 100) from None
        raise
    if not data.get("access_token"):
        raise MetaError("Meta gave no access. Connect again")
    return data["access_token"]


def accounts_of(token) -> list[str]:
    """The messaging accounts this token really covers, newest first. This is the proof of ownership."""
    app_token = f"{settings.WHATSAPP_APP_ID}|{settings.WHATSAPP_APP_SECRET}"
    data = _call("GET", "debug_token", app_token, params={"input_token": token}).get("data") or {}
    if not data.get("is_valid") or str(data.get("app_id")) != settings.WHATSAPP_APP_ID:
        raise MetaError("Meta did not confirm this access. Connect again")
    covers = {row.get("scope"): [str(i) for i in row.get("target_ids") or []] for row in data.get("granular_scopes") or []}
    manage, message = (covers.get(name, []) for name in PERMISSIONS)
    found = [account for account in manage if account in message]
    if not found:
        raise MetaError("Meta did not give every permission that is needed. Connect again and leave everything ticked")
    return found


def numbers_of(account_id, token) -> list[dict]:
    rows = _call("GET", f"{account_id}/phone_numbers", token, params={"fields": NUMBER_FIELDS, "limit": 100})
    return [row for row in rows.get("data") or [] if row.get("id")]


def number(phone_number_id, token) -> dict:
    return _call("GET", phone_number_id, token, params={"fields": NUMBER_FIELDS})


def health(phone_number_id, token) -> tuple[str, str]:
    """Whether the number can send now: AVAILABLE, LIMITED or BLOCKED, and Meta's reason."""
    found = _call("GET", phone_number_id, token, params={"fields": "health_status"}).get("health_status") or {}
    reasons = []
    for part in found.get("entities") or []:
        reasons += [str(line) for line in part.get("additional_info") or []]
        for error in part.get("errors") or []:
            reasons.append(f"{error.get('error_description') or ''} {error.get('possible_solution') or ''}".strip())
    return found.get("can_send_message") or "AVAILABLE", " ".join(dict.fromkeys(filter(None, reasons)))[:400]


def subscribe(account_id, token):
    _call("POST", f"{account_id}/subscribed_apps", token)


def unsubscribe(account_id, token):
    _call("DELETE", f"{account_id}/subscribed_apps", token)


def register(phone_number_id, token, pin):
    _call("POST", f"{phone_number_id}/register", token, json={"messaging_product": "whatsapp", "pin": pin})
