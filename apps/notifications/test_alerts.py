"""Who hears about what, how often, and how it reaches a phone."""

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.billing.services import provision_restaurant
from apps.customers.models import RestaurantCustomer
from apps.expenses.models import Bill, ExpenseCategory
from apps.inventory.models import InventoryItem, Unit
from apps.menu.models import DishCostRecord, MenuItem
from apps.notifications import push, webpush
from apps.notifications.daily import check_restaurant
from apps.notifications.models import Notification, PushDevice
from apps.notifications.services import notify
from apps.restaurants.models import RestaurantMembership, Role

User = get_user_model()
pytestmark = pytest.mark.django_db
TODAY = date(2026, 3, 18)  # a Wednesday, and not a payroll day

# The worked example of RFC 8291, appendix A.
UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
UA_AUTH = "BTBZMqHH6r4Tts7J_aSIgg"


def test_encryption_matches_the_standard():
    sender = ec.derive_private_key(
        int.from_bytes(webpush.unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1()
    )
    body = webpush.encrypt(
        b"When I grow up, I want to be a watermelon",
        UA_PUBLIC,
        UA_AUTH,
        sender=sender,
        salt=webpush.unb64("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert webpush.b64(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl"
        "7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )


@pytest.mark.parametrize(
    "url, fine",
    [
        ("https://fcm.googleapis.com/fcm/send/abc", True),
        ("https://updates.push.services.mozilla.com/wpush/v2/abc", True),
        ("https://web.push.apple.com/abc", True),
        ("http://fcm.googleapis.com/fcm/send/abc", False),
        ("https://127.0.0.1/abc", False),
        ("https://fcm.googleapis.com.evil.test/abc", False),
        ("https://evil.test/push.apple.com", False),
        ("https://fcm.googleapis.com:8080/abc", False),
        ("https://fcm.googleapis.com@evil.test/abc", False),
    ],
)
def test_only_real_push_services_are_called(url, fine):
    assert webpush.allowed_endpoint(url) is fine


@pytest.fixture
def shop():
    owner = User.objects.create_user(email="boss@alerts.test", password="demo1234", user_kind="staff")
    restaurant = provision_restaurant(owner=owner, name="Alert House")
    Notification.objects.filter(restaurant=restaurant).delete()

    def client(user):
        api = APIClient()
        api.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}", HTTP_X_RESTAURANT_ID=str(restaurant.id)
        )
        return api

    def staff(role):
        user = User.objects.create_user(email=f"{role}@alerts.test", password="demo1234", user_kind="staff")
        RestaurantMembership.objects.create(user=user, restaurant=restaurant, role=Role.objects.get(code=role))
        return user

    return SimpleNamespace(restaurant=restaurant, owner=owner, client=client, staff=staff, boss=client(owner))


def device(api, name="one", url="/api/v1/notifications/devices/"):
    body = {"endpoint": f"https://fcm.googleapis.com/fcm/send/{name}", "p256dh": UA_PUBLIC, "auth": UA_AUTH}
    return api.post(url, body, format="json")


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append(SimpleNamespace(url=url, **kwargs))
        return SimpleNamespace(status_code=410 if "gone" in url else 201)

    monkeypatch.setattr(webpush.requests, "post", post)
    return calls


def titles(api):
    return [row["title"] for row in api.get("/api/v1/notifications/").data]


def test_each_role_sees_only_its_own_alerts(shop):
    notify(shop.restaurant, "payables", "Rent is due")
    notify(shop.restaurant, "bill_requested", "Table 4")
    waiter = shop.client(shop.staff("waiter"))
    assert titles(waiter) == ["Table 4"]
    assert titles(shop.boss) == ["Table 4", "Rent is due"]
    hidden = Notification.objects.get(title="Rent is due")
    assert waiter.patch(f"/api/v1/notifications/{hidden.pk}/", {"is_read": True}, format="json").status_code == 404


def test_reading_is_personal_and_alerts_cannot_be_edited(shop):
    alert = notify(shop.restaurant, "bill_requested", "Table 4")
    notify(shop.restaurant, "bill_requested", "Table 5")
    waiter = shop.client(shop.staff("waiter"))
    res = shop.boss.patch(f"/api/v1/notifications/{alert.pk}/", {"is_read": True, "title": "x"}, format="json")
    assert res.data["is_read"] is True and res.data["title"] == "Table 4"
    assert [row["is_read"] for row in waiter.get("/api/v1/notifications/").data] == [False, False]
    assert waiter.post("/api/v1/notifications/read-all/").status_code == 200
    assert all(row["is_read"] for row in waiter.get("/api/v1/notifications/").data)
    assert shop.boss.post("/api/v1/notifications/", {"title": "x"}, format="json").status_code == 405


def test_push_reaches_the_right_devices_once(shop, sent):
    waiter = shop.staff("waiter")
    assert device(shop.boss, "boss").status_code == 201
    assert device(shop.client(waiter), "waiter").status_code == 201
    alert = notify(shop.restaurant, "payables", "Rent is due", "₹20,000")
    assert push.deliver(alert.pk) == 1
    assert push.deliver(alert.pk) == 0
    assert [call.url for call in sent] == ["https://fcm.googleapis.com/fcm/send/boss"]
    assert b"Rent" not in sent[0].data
    token = sent[0].headers["Authorization"].split("t=")[1].split(",")[0]
    claims = jwt.decode(
        token, webpush.server_key().public_key(), algorithms=["ES256"], audience="https://fcm.googleapis.com"
    )
    assert claims["sub"].startswith(("mailto:", "https://"))


def test_a_muted_kind_stays_in_the_list_but_is_not_pushed(shop, sent):
    device(shop.boss)
    res = shop.boss.put("/api/v1/notifications/choices/", {"code": "payables", "push": False}, format="json")
    assert {row["code"]: row["push"] for row in res.data["kinds"]}["payables"] is False
    assert push.deliver(notify(shop.restaurant, "payables", "Rent").pk) == 0
    assert push.deliver(notify(shop.restaurant, "expiry", "Milk").pk) == 1
    assert "Rent" in titles(shop.boss)
    waiter = shop.client(shop.staff("waiter"))
    assert waiter.put("/api/v1/notifications/choices/", {"code": "payables", "push": True}, format="json").status_code == 400


def test_devices_that_are_gone_or_passed_on(shop, sent):
    device(shop.boss, "gone")
    push.deliver(notify(shop.restaurant, "expiry", "Milk").pk)
    assert not PushDevice.objects.exists()
    waiter = shop.staff("waiter")
    device(shop.boss, "shared")
    device(shop.client(waiter), "shared")
    assert PushDevice.objects.get().user == waiter
    body = {"endpoint": "https://10.0.0.5/x", "p256dh": UA_PUBLIC, "auth": UA_AUTH}
    assert shop.boss.post("/api/v1/notifications/devices/", body, format="json").status_code == 400
    bad = {"endpoint": "https://fcm.googleapis.com/fcm/send/z", "p256dh": "AAAA", "auth": UA_AUTH}
    assert shop.boss.post("/api/v1/notifications/devices/", bad, format="json").status_code == 400
    shop.client(waiter).delete(
        "/api/v1/notifications/devices/", {"endpoint": "https://fcm.googleapis.com/fcm/send/shared"}, format="json"
    )
    assert not PushDevice.objects.exists()


def test_the_same_event_is_told_once(shop):
    assert notify(shop.restaurant, "expiry", "Milk", key="a")
    assert notify(shop.restaurant, "expiry", "Milk", key="a") is None
    assert Notification.objects.filter(restaurant=shop.restaurant).count() == 1


def _bill(shop, due, *, confirmed=True, payee="Landlord"):
    category = ExpenseCategory.objects.filter(restaurant=shop.restaurant).first()
    return Bill.objects.create(
        restaurant=shop.restaurant,
        category=category or ExpenseCategory.objects.create(restaurant=shop.restaurant, name="Rent"),
        payee=payee,
        amount=Decimal("20000"),
        due_date=due,
        confirmed_at=timezone.now() if confirmed else None,
    )


def test_a_bill_is_mentioned_before_on_and_after_its_day_but_not_every_day(shop):
    _bill(shop, TODAY)
    told = []
    for offset in range(-6, 16):
        day = TODAY + timedelta(days=offset)
        before = Notification.objects.count()
        assert check_restaurant(shop.restaurant, day) == []
        assert check_restaurant(shop.restaurant, day) == []
        if Notification.objects.count() > before:
            told.append(offset)
    assert told == [-3, 0, 1, 7, 14]
    last = Notification.objects.filter(kind="payables").order_by("created_at").last()
    assert last.title == "1 bill overdue"
    assert "Landlord · ₹20,000" in last.body


def test_a_paid_bill_is_not_mentioned(shop):
    bill = _bill(shop, TODAY)
    bill.amount_paid = bill.amount
    bill.save()
    check_restaurant(shop.restaurant, TODAY)
    assert not Notification.objects.exists()


def test_expiring_food_and_dearer_dishes(shop):
    unit, _ = Unit.objects.get_or_create(code="kg", defaults={"name": "Kilo"})
    item = {"restaurant": shop.restaurant, "unit": unit, "quantity": Decimal("2")}
    InventoryItem.objects.create(name="Milk", expiry=TODAY, **item)
    InventoryItem.objects.create(name="Curd", expiry=TODAY + timedelta(days=20), **item)
    dish = MenuItem.objects.create(
        restaurant=shop.restaurant, name="Payasam", price=Decimal("105"), cost=Decimal("90")
    )
    check_restaurant(shop.restaurant, TODAY - timedelta(days=1))
    assert not Notification.objects.filter(kind="food_cost").exists()  # the first day only sets the starting point
    MenuItem.objects.filter(pk=dish.pk).update(cost=Decimal("95"))
    assert check_restaurant(shop.restaurant, TODAY) == []
    assert "Use first: Milk." in Notification.objects.get(kind="expiry", key=f"expiry:{TODAY}").body
    alert = Notification.objects.get(kind="food_cost")
    assert "Payasam" in alert.body
    assert DishCostRecord.objects.filter(menu_item=dish).count() == 2
    check_restaurant(shop.restaurant, TODAY + timedelta(days=1))
    assert Notification.objects.filter(kind="food_cost").count() == 1


def test_an_app_order_tells_the_staff_and_then_the_customer(shop, sent):
    dish = MenuItem.objects.create(restaurant=shop.restaurant, name="Biriyani", price=Decimal("200"))
    user = User.objects.create_user(email="guest@alerts.test", password="demo1234", user_kind="customer", phone="9000011111")
    guest, store = APIClient(), f"/api/v1/storefront/{shop.restaurant.slug}"
    guest.force_authenticate(user)
    assert device(guest, "guest", f"{store}/alerts/devices/").status_code == 201
    body = {"order_type": "takeaway", "items": [{"menu_item": str(dish.pk), "name": "x", "quantity": 2, "unit_price": "1"}]}
    order = guest.post(f"{store}/checkout/", body, format="json").data
    assert Notification.objects.get(kind="new_order").title == f"New order {order['number']} · Takeaway"
    for _ in range(2):
        shop.boss.post(f"/api/v1/orders/{order['id']}/transition/", {"status": "ready"}, format="json")
    news = guest.get(f"{store}/alerts/").data
    assert [row["title"] for row in news] == [f"Your order {order['number']} is ready"]
    assert push.deliver(news[0]["id"]) == 1
    assert "is ready" not in " ".join(titles(shop.boss))
    assert guest.get("/api/v1/notifications/", HTTP_X_RESTAURANT_ID=str(shop.restaurant.id)).status_code == 403
    guest.post(f"{store}/alerts/")
    assert guest.get(f"{store}/alerts/").data[0]["is_read"] is True
    assert RestaurantCustomer.objects.get(user=user).name
