"""One WhatsApp number per restaurant. Meta is played by a small stand-in that keeps what it was asked."""

import hashlib
import hmac
import json
import re
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import requests
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounting.test_money_flow import API, _client
from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.billing.services import provision_restaurant
from apps.notifications.models import Notification
from apps.restaurants.models import RestaurantMembership, Role
from apps.whatsapp import crypt, webhooks
from apps.whatsapp.models import Connection, WebhookEvent

pytestmark = pytest.mark.django_db
WA, HOOK = f"{API}/whatsapp/", f"{API}/webhooks/whatsapp/"
SECRET, APP = "app-secret-for-tests", "111"
OLD_KEY, NEW_KEY = Fernet.generate_key().decode(), Fernet.generate_key().decode()


class Meta:
    """Answers like graph.facebook.com for tokens named token-<account>."""

    def __init__(self):
        self.calls, self.fail = [], {}
        self.accounts = {"900": ["501"], "901": ["502"]}
        self.numbers = {n: {"platform_type": "NOT_APPLICABLE", "is_on_biz_app": False} for n in ("501", "502", "503")}
        self.health = {"can_send_message": "AVAILABLE"}
        self.scopes = ("whatsapp_business_management", "whatsapp_business_messaging")
        self.app, self.pin, self.old_pin = APP, None, None

    def row(self, n):
        return {"id": n, "display_phone_number": f"+91 90000 00{n}", "verified_name": f"Shop {n}", "quality_rating": "GREEN", **self.numbers[n]}

    def request(self, method, url, *, params, json, headers, timeout, allow_redirects):
        path = re.sub(r"^https://graph\.facebook\.com/v[\d.]+/", "", url)
        assert path != url and allow_redirects is False
        self.calls.append((method, path))
        token = headers.get("Authorization", "").removeprefix("Bearer ")
        for name, (status, error) in self.fail.items():
            if path.endswith(name):
                if status is None:
                    raise requests.ConnectionError(f"{url}?client_secret={SECRET}")
                return self.answer({"error": error}, status)
        if path == "oauth/access_token":
            assert params["client_secret"] == SECRET
            return self.answer({"access_token": params["code"].replace("code", "token")})
        if path == "debug_token":
            assert token == f"{APP}|{SECRET}"
            ids = [params["input_token"].split("-")[1]]
            return self.answer({"data": {"is_valid": True, "app_id": self.app, "granular_scopes": [{"scope": s, "target_ids": ids} for s in self.scopes]}})
        account = token.split("-")[1]
        assert params["appsecret_proof"] == hmac.new(SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()
        if path.endswith("/phone_numbers"):
            assert path.startswith(f"{account}/")
            return self.answer({"data": [self.row(n) for n in self.accounts[account]]})
        if path.endswith("/subscribed_apps"):
            assert path.startswith(f"{account}/")
        elif path.endswith("/register"):
            number = path.split("/")[0]
            assert number in self.accounts[account]
            if self.old_pin and json["pin"] != self.old_pin:
                return self.answer({"error": {"code": 133005, "message": "Two step verification PIN Mismatch"}}, 400)
            self.pin = json["pin"]
            self.numbers[number]["platform_type"] = "CLOUD_API"
        else:
            assert path in self.accounts[account]
            return self.answer({"health_status": self.health} if params["fields"] == "health_status" else self.row(path))
        return self.answer({"success": True})

    @staticmethod
    def answer(data, status=200):
        return SimpleNamespace(status_code=status, json=lambda: data)

    def asked(self, end):
        return [call for call in self.calls if call[1].endswith(end)]


@pytest.fixture(autouse=True)
def meta(settings):
    settings.WHATSAPP_APP_ID, settings.WHATSAPP_APP_SECRET = APP, SECRET
    settings.WHATSAPP_VERIFY_TOKEN, settings.WHATSAPP_TOKEN_KEY = "verify-me", OLD_KEY
    settings.WHATSAPP_GRAPH_URL = "https://graph.facebook.com"
    settings.WHATSAPP_RESTAURANTS = {"all"}
    fake = Meta()
    with patch("apps.whatsapp.graph.requests.request", fake.request), patch("apps.whatsapp.tasks.handle_event.apply_async"):
        yield fake


def _shop(name):
    owner = User.objects.create_user(email=f"{name}@test.com", password="demo1234", user_kind="staff")
    restaurant = provision_restaurant(owner=owner, name=name)
    return SimpleNamespace(restaurant=restaurant, owner=owner, api=_client(restaurant, owner))


@pytest.fixture
def one():
    return _shop("One")


@pytest.fixture
def two():
    return _shop("Two")


def _send(s, path, body=None, expect=200):
    res = s.api.post(f"{WA}{path}/", body or {}, format="json")
    assert res.status_code == expect, res.data
    return res.data


def _connect(s, account="900", expect=200, **extra):
    attempt = _send(s, "start")["attempt"]
    return _send(s, "connect", {"attempt": str(attempt), "code": f"code-{account}", **extra}, expect)


def _row(s):
    return Connection.objects.get(restaurant=s.restaurant)


def _hook(body, secret=SECRET, **headers):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    sign = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return APIClient().generic("POST", HOOK, raw, content_type="application/json", **{"HTTP_X_HUB_SIGNATURE_256": sign, **headers})


def _event(field, value, account="900", when=None):
    when = int((when or timezone.now() + timezone.timedelta(seconds=5)).timestamp())
    entry = {"id": account, "time": when, "changes": [{"field": field, "value": value}]}
    return {"object": "whatsapp_business_account", "entry": [entry]}


def _deliver(body):
    assert _hook(body).status_code == 200
    for event in WebhookEvent.objects.filter(done_at=None):
        assert webhooks.handle(event.pk)


# ---- connecting ----


def test_an_owner_connects_and_nothing_secret_is_readable(one, meta):
    data = _connect(one, account_id="900", phone_number_id="501")
    assert (data["status"], data["number"], data["name"]) == ("connected", "+91 90000 00501", "Shop 501")
    conn = _row(one)
    assert "token-900" not in conn.token and crypt.decrypt(conn.token) == "token-900"
    assert crypt.decrypt(conn.pin) == meta.pin and re.fullmatch(r"\d{6}", meta.pin)
    assert meta.asked("subscribed_apps") == [("POST", "900/subscribed_apps")]
    log = AuditLog.objects.get(action="whatsapp.connected")
    seen = json.dumps([data, one.api.get(WA).data, log.payload, log.label], default=str)
    for secret in ("token-900", "code-900", SECRET, conn.token, conn.pin, meta.pin):
        assert secret not in seen


def test_ids_from_the_browser_cannot_claim_an_account_the_token_does_not_cover(one, two, meta):
    _connect(two, "901")
    assert "did not give us access" in str(_connect(one, "900", 400, account_id="901", phone_number_id="502"))
    assert "No phone number" in str(_connect(one, "900", 400, account_id="900", phone_number_id="502"))
    assert not _row(one).token and _row(two).phone_number_id == "502"


def test_a_number_belongs_to_one_restaurant(one, two, meta):
    _connect(one)
    assert "another restaurant" in str(_connect(two, "900", 400))
    assert _row(two).phone_number_id is None and not _row(two).token
    assert one.api.delete(WA).data["status"] == "disconnected"
    assert _connect(two)["status"] == "connected"


@pytest.mark.parametrize("change", [{"app": "222"}, {"scopes": ("whatsapp_business_management",)}])
def test_a_token_for_another_app_or_without_every_permission_is_refused(one, meta, change):
    for name, value in change.items():
        setattr(meta, name, value)
    _connect(one, expect=400)
    assert not _row(one).token


def test_a_sign_up_works_once_for_its_own_person_and_restaurant(one, two):
    attempt = str(_send(one, "start")["attempt"])
    body = {"attempt": attempt, "code": "code-900"}
    _send(two, "connect", body, 400)
    partner = User.objects.create_user(email="partner@test.com", password="demo1234", user_kind="staff")
    RestaurantMembership.objects.create(user=partner, restaurant=one.restaurant, role=Role.objects.get(code="owner"))
    _send(SimpleNamespace(api=_client(one.restaurant, partner)), "connect", body, 400)
    Connection.objects.update(attempt_at=timezone.now() - timezone.timedelta(hours=2))
    _send(one, "connect", body, 400)
    Connection.objects.update(attempt_at=timezone.now())
    _send(one, "connect", body)
    _send(one, "connect", body, 400)
    _send(one, "connect", {"attempt": str(uuid4()), "code": "code-900"}, 400)
    _send(one, "start", expect=400)


def test_several_numbers_need_the_choice_and_app_numbers_are_refused(one, meta):
    meta.accounts["900"] = ["501", "503"]
    assert "several numbers" in str(_connect(one, expect=400))
    meta.numbers["503"]["is_on_biz_app"] = True
    assert "Business app" in str(_connect(one, expect=400, phone_number_id="503"))
    assert _connect(one, phone_number_id="501")["number"].endswith("501")


def test_a_failed_step_is_repeated_without_a_new_sign_up(one, meta):
    meta.fail["/register"] = (500, {"code": 2, "message": "x"})
    data = _connect(one)
    assert data["status"] == "attention" and "busy" in data["problem"]
    pin = crypt.decrypt(_row(one).pin)
    meta.fail.clear()
    assert _send(one, "check")["status"] == "connected"
    assert meta.pin == pin and len(meta.asked("subscribed_apps")) == 1


def test_a_number_with_an_old_pin_asks_for_it(one, meta):
    meta.old_pin = "123456"
    data = _connect(one)
    assert data["needs_pin"] and data["status"] == "attention"
    _send(one, "check", {"pin": "12"}, 400)
    assert _send(one, "check", {"pin": "999999"})["needs_pin"]
    data = _send(one, "check", {"pin": "123456"})
    assert data["status"] == "connected" and not data["needs_pin"]


def test_a_registered_number_is_not_registered_again(one, meta):
    meta.numbers["501"]["platform_type"] = "CLOUD_API"
    assert _connect(one)["status"] == "connected"
    assert not meta.asked("/register")


def test_connected_means_that_meta_lets_it_send(one, meta):
    meta.health = {"can_send_message": "LIMITED", "entities": [{"additional_info": ["Name not approved yet."]}]}
    data = _connect(one)
    assert (data["status"], data["problem"]) == ("connected", "Name not approved yet.")
    meta.health = {"can_send_message": "BLOCKED", "entities": [{"errors": [{"error_description": "No card.", "possible_solution": "Add one."}]}]}
    data = _send(one, "check")
    assert (data["status"], data["problem"]) == ("attention", "No card. Add one.")


def test_when_meta_is_down_a_working_number_stays_connected_and_no_secret_is_logged(one, meta, caplog):
    _connect(one)
    meta.fail["501"] = (None, None)
    assert "did not answer" in str(_send(one, "check", expect=400))
    assert _row(one).status == "connected"
    meta.fail = {"501": (401, {"code": 190, "message": "bad token"})}
    data = _send(one, "check")
    assert data["status"] == "attention" and "Connect it again" in data["problem"]
    meta.fail.clear()
    assert _connect(one)["status"] == "connected", "a refused number can be connected again"
    assert caplog.text and SECRET not in caplog.text and "token-900" not in caplog.text


def test_disconnecting_wipes_the_access_even_when_meta_is_down(one, meta):
    _connect(one)
    meta.fail["subscribed_apps"] = (None, None)
    assert one.api.delete(WA).status_code == 200
    conn = _row(one)
    assert (conn.token, conn.pin, conn.phone_number_id, conn.account_id) == ("", "", None, "")
    assert AuditLog.objects.filter(action="whatsapp.disconnected").count() == 1


def test_branches_sharing_an_account_do_not_cut_each_other_off(one, two, meta):
    meta.accounts["900"] = ["501", "503"]
    _connect(one, phone_number_id="501")
    _connect(two, phone_number_id="503")
    one.api.delete(WA)
    assert ("DELETE", "900/subscribed_apps") not in meta.calls
    two.api.delete(WA)
    assert ("DELETE", "900/subscribed_apps") in meta.calls


def test_a_disconnect_during_a_check_wins(one, meta):
    _connect(one)
    conn, request = _row(one), meta.request
    from apps.whatsapp import services

    def slow(method, url, **rest):
        if rest["params"].get("fields") == "health_status":
            services.clear(_row(one))
        return request(method, url, **rest)

    with patch("apps.whatsapp.graph.requests.request", slow):
        services.finish(conn)
    assert _row(one).status == "disconnected" and not _row(one).token


# ---- who may do what ----


def test_only_owners_connect_and_only_those_allowed_look(one, meta):
    def person(code):
        role = Role.objects.get(restaurant=one.restaurant, code__startswith=code)
        user = User.objects.create_user(email=f"{code}@test.com", password="demo1234", user_kind="staff")
        RestaurantMembership.objects.create(user=user, restaurant=one.restaurant, role=role)
        return _client(one.restaurant, user)

    _connect(one)
    manager, waiter = person("manager"), person("waiter")
    assert manager.get(WA).data["can_connect"] is False
    assert waiter.get(WA).status_code == 403
    admin = User.objects.create_user(email="admin@test.com", password="demo1234", user_kind="platform")
    staff = _client(one.restaurant, admin)
    for api in (manager, waiter, staff):
        assert api.delete(WA).status_code == 403
        for path in ("start", "connect", "check"):
            assert api.post(f"{WA}{path}/", {}, format="json").status_code == 403
    assert APIClient().get(WA).status_code == 401
    bare = APIClient()
    bare.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(admin)}")
    assert bare.get(WA).status_code == 400
    assert _row(one).status == "connected"


def test_an_owner_cannot_reach_another_restaurants_number(one, two):
    _connect(one)
    assert two.api.get(WA).data["number"] == ""
    two.api.delete(WA)
    _send(two, "check", expect=400)
    crossed = _client(one.restaurant, two.owner)
    assert crossed.get(WA).status_code == 403 and crossed.delete(WA).status_code == 403
    assert _row(one).status == "connected"


@pytest.mark.parametrize("name", ["WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_TOKEN_KEY"])
def test_without_a_key_on_the_server_nobody_can_start(one, settings, name):
    setattr(settings, name, "")
    assert one.api.get(WA).data["ready"] is False
    _send(one, "start", expect=400)


def test_only_chosen_restaurants_can_connect(one, two, settings, meta):
    settings.WHATSAPP_RESTAURANTS = set()
    for shop in (one, two):
        assert shop.api.get(WA).data["ready"] is False
        _send(shop, "start", expect=400)

    settings.WHATSAPP_RESTAURANTS = {one.restaurant.slug}
    assert (one.api.get(WA).data["ready"], two.api.get(WA).data["ready"]) == (True, False)
    _send(two, "start", expect=400)
    _send(two, "connect", {"attempt": str(uuid4()), "code": "code-901"}, 400)
    assert not meta.calls and not Connection.objects.filter(restaurant=two.restaurant).exists()
    _connect(one)


def test_a_connected_restaurant_that_is_no_longer_chosen_can_check_and_leave(one, settings):
    _connect(one)
    settings.WHATSAPP_RESTAURANTS = set()
    assert one.api.get(WA).data["ready"] is True
    assert _send(one, "check")["status"] == "connected"
    assert one.api.delete(WA).data["ready"] is False
    assert _row(one).token == ""
    _send(one, "start", expect=400)


def test_the_key_can_be_changed_and_a_lost_key_asks_to_connect_again(one, settings):
    _connect(one)
    settings.WHATSAPP_TOKEN_KEY = f"{NEW_KEY},{OLD_KEY}"
    assert _send(one, "check")["status"] == "connected"
    settings.WHATSAPP_TOKEN_KEY = NEW_KEY
    data = _send(one, "check")
    assert data["status"] == "attention" and "Connect it again" in data["problem"]


# ---- what Meta sends ----


def test_meta_can_verify_the_address(settings):
    ask = {"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"}
    res = APIClient().get(HOOK, ask)
    assert (res.status_code, res.content) == (200, b"42") and res["Content-Type"].startswith("text/plain")
    assert APIClient().get(HOOK, {**ask, "hub.verify_token": "é"}).status_code == 403
    settings.WHATSAPP_VERIFY_TOKEN = ""
    assert APIClient().get(HOOK, {**ask, "hub.verify_token": ""}).status_code == 403


def test_only_what_meta_signed_is_accepted(settings):
    body = _event("messages", {})
    assert _hook(body, secret="wrong").status_code == 403
    for bad in ("", "sha256=", "sha256=é", "sha1=" + "0" * 40):
        assert _hook(body, HTTP_X_HUB_SIGNATURE_256=bad).status_code == 403
    assert _hook(b"not json").status_code == 400
    assert _hook(b"\xff").status_code == 400
    assert _hook({"object": "page"}).status_code == 200 and _hook(b"[]").status_code == 200
    settings.WHATSAPP_APP_SECRET = ""
    assert _hook(body, secret="").status_code == 503
    assert not WebhookEvent.objects.exists()


def test_bodies_of_3_mb_arrive_and_larger_ones_do_not():
    assert _hook({**_event("messages", {}), "pad": "x" * 3_100_000}).status_code == 200
    assert _hook({**_event("messages", {}), "pad": "x" * 4_300_000}).status_code == 413
    assert WebhookEvent.objects.count() == 1


def test_a_message_reaches_only_its_own_restaurant_and_its_text_is_not_kept(one, two):
    _connect(one)
    _connect(two, "901")
    text = {"metadata": {"phone_number_id": "501"}, "messages": [{"text": {"body": "private words"}}]}
    body = _event("messages", text, account="901")
    _deliver(body)
    assert _row(one).last_event_at and not _row(two).last_event_at
    assert _hook(body).status_code == 200
    event = WebhookEvent.objects.get()
    assert event.done_at and event.body == ""


def test_an_event_is_saved_when_the_queue_is_down_and_swept_up_later(one):
    _connect(one)
    with patch("apps.whatsapp.tasks.handle_event.apply_async", side_effect=OSError):
        assert _hook(_event("messages", {"metadata": {"phone_number_id": "501"}})).status_code == 200
    WebhookEvent.objects.update(created_at=timezone.now() - timezone.timedelta(minutes=5))
    assert webhooks.sweep() == 1 and _row(one).last_event_at
    WebhookEvent.objects.update(created_at=timezone.now() - timezone.timedelta(days=9))
    webhooks.sweep()
    assert not WebhookEvent.objects.exists()


def test_a_broken_event_is_tried_again_but_not_for_ever(one):
    _hook(_event("messages", {}))
    old = timezone.now() - timezone.timedelta(minutes=5)
    WebhookEvent.objects.update(created_at=old)
    with patch("apps.whatsapp.webhooks._apply", side_effect=RuntimeError("private words")):
        for _ in range(12):
            webhooks.sweep()
    event = WebhookEvent.objects.get()
    assert (event.tries, event.error, event.done_at) == (10, "RuntimeError", None)


@pytest.mark.parametrize("junk", [None, 5, "x", [1], [{"changes": 3}], [{"id": 1, "changes": [None, {"field": "messages", "value": []}, {"field": "account_update"}]}]])
def test_odd_shapes_do_no_harm(junk):
    _deliver({"object": "whatsapp_business_account", "entry": junk})


def test_losing_the_access_at_meta_wipes_it_here_and_tells_the_owner(one, two):
    _connect(one)
    _connect(two, "901")
    _deliver(_event("account_update", {"event": "PARTNER_REMOVED", "waba_info": {"waba_id": "900"}}, account="777"))
    conn = _row(one)
    assert conn.status == "disconnected" and not conn.token and "removed" in conn.problem
    assert _row(two).status == "connected"
    assert Notification.objects.get(kind="whatsapp").restaurant == one.restaurant


def test_an_old_or_foreign_removal_does_not_break_a_new_connection(one):
    _connect(one)
    gone = {"event": "PARTNER_REMOVED", "waba_info": {"waba_id": "900"}}
    _deliver(_event("account_update", gone, when=timezone.now() - timezone.timedelta(hours=1)))
    other = {"event": "PARTNER_APP_UNINSTALLED", "waba_info": {"waba_id": "900", "partner_app_id": "999"}}
    _deliver(_event("account_update", other))
    _deliver(_event("account_update", {"event": "ACCOUNT_VIOLATION", "phone_number": "919999999999"}))
    assert _row(one).status == "connected"


def test_a_ban_and_its_end(one):
    _connect(one)
    ban = lambda state: {"event": "DISABLED_UPDATE", "ban_info": {"waba_ban_state": state}}  # noqa: E731
    _deliver(_event("account_update", ban("DISABLE")))
    assert _row(one).status == "attention" and "switched off" in _row(one).problem
    _deliver(_event("account_update", ban("REINSTATE")))
    assert (_row(one).status, _row(one).problem) == ("connected", "")


def test_the_key_command_makes_keys_that_work(settings, capsys):
    call_command("make_whatsapp_keys")
    made = dict(line.split("=", 1) for line in capsys.readouterr().out.split())
    settings.WHATSAPP_TOKEN_KEY = made["WHATSAPP_TOKEN_KEY"]
    assert crypt.key_works() and len(made["WHATSAPP_VERIFY_TOKEN"]) > 30
