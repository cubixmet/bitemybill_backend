"""Module charges by the day, one bill a month from the wallet, and money added online."""

import hashlib
import hmac
import json
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management import call_command
from rest_framework.test import APIClient

from apps.accounting.test_money_flow import API, _client
from apps.accounts.models import User
from apps.billing import charging
from apps.billing.models import CatalogModule, ModuleDay, RazorpayOrder, UsageTransaction, Wallet, WalletTransaction
from apps.billing.services import apply_top_up, ensure_catalog_and_roles, provision_restaurant
from apps.billing.tasks import daily_charges
from apps.restaurants.constants import CATALOG_MODULES

pytestmark = pytest.mark.django_db
WALLET = f"{API}/billing/wallet/"


@pytest.fixture(autouse=True)
def prices(settings):
    """Prices of our own, so that a new price list does not change what is tested."""
    settings.BILLING_GST_PERCENT = D(18)
    ensure_catalog_and_roles()
    for code, price in {"orders": 199, "kitchen": 99, "loyalty": 99}.items():
        CatalogModule.objects.filter(code=code).update(monthly_price=price)


def _shop(name="Shop", modules=("orders", "kitchen"), start=date(2026, 11, 1), balance=0):
    owner = User.objects.create_user(email=f"{name}@test.com", password="demo1234", user_kind="staff")
    r = provision_restaurant(owner=owner, name=name, modules=list(modules))
    Wallet.objects.filter(restaurant=r).update(billing_from=start, balance=balance)
    r.enabled_modules.update(enabled_at="2026-01-01T00:00Z")
    return SimpleNamespace(r=r, owner=owner, api=_client(r, owner))


def _live(shop, first, last):
    day = first
    while day <= last:
        charging.note_days(shop.r, day)
        charging.close_months(shop.r, day)
        day += charging.ONE_DAY
    shop.r.refresh_from_db()


def _wallet(shop):
    return Wallet.objects.get(restaurant=shop.r)


def test_a_full_month_costs_the_monthly_price_plus_gst_once():
    shop = _shop(balance=1000)
    _live(shop, date(2026, 11, 1), date(2026, 12, 3))
    usage = UsageTransaction.objects.get(restaurant=shop.r)
    assert (usage.subtotal, usage.tax, usage.total) == (D("298"), D("53.64"), D("351.64"))
    assert usage.status == "paid" and _wallet(shop).balance == D("648.36")
    assert {(x.label, x.days, x.amount) for x in usage.lines.all()} == {("Orders & POS", 30, D(199)), ("Kitchen", 30, D(99))}
    # Again on the same day, and through the timer's own way in.
    charging.close_months(shop.r, date(2026, 12, 3))
    assert _wallet(shop).balance == D("648.36") and UsageTransaction.objects.filter(restaurant=shop.r).count() == 1


def test_without_gst_only_the_price_is_charged(settings):
    settings.BILLING_GST_PERCENT = D(0)
    shop = _shop(balance=1000)
    _live(shop, date(2026, 11, 1), date(2026, 12, 1))
    usage = UsageTransaction.objects.get(restaurant=shop.r)
    assert (usage.tax, usage.total) == (0, D(298)) and _wallet(shop).balance == 702


@pytest.mark.parametrize(("start", "days", "cost"), [(date(2026, 10, 1), 31, "199"), (date(2026, 10, 22), 10, "66.33"), (date(2027, 2, 1), 28, "185.73")])
def test_part_months_and_long_months(start, days, cost):
    shop = _shop(modules=["orders"], start=start, balance=1000)
    _live(shop, start, charging.next_month(start))
    usage = UsageTransaction.objects.get(restaurant=shop.r)
    assert usage.subtotal == D(cost) and usage.lines.get().days == days


def test_a_module_counts_for_each_day_it_was_on_at_any_moment():
    shop = _shop(balance=1000)
    today = charging.timezone.localdate()
    Wallet.objects.filter(restaurant=shop.r).update(billing_from=today)
    ModuleDay.objects.all().delete()
    for codes in (["orders", "loyalty"], ["orders"]):
        assert shop.api.post(f"{API}/restaurants/current/modules/", {"modules": codes}, format="json").status_code == 200
    charging.note_days(shop.r, today + charging.ONE_DAY)
    days = dict(ModuleDay.objects.filter(restaurant=shop.r).values_list("module__code").annotate(n=charging.Count("id")))
    assert days == {"orders": 2, "kitchen": 1, "loyalty": 1}


def test_a_new_price_counts_from_that_day_only():
    shop = _shop(modules=["orders"], balance=1000)
    _live(shop, date(2026, 11, 1), date(2026, 11, 15))
    CatalogModule.objects.filter(code="orders").update(monthly_price=399)
    _live(shop, date(2026, 11, 16), date(2026, 12, 1))
    assert UsageTransaction.objects.get(restaurant=shop.r).subtotal == D("299")


def test_missed_days_are_filled_in_but_not_a_long_gap():
    shop = _shop(modules=["orders"])
    charging.note_days(shop.r, date(2026, 11, 1))
    charging.note_days(shop.r, date(2026, 11, 5))
    assert ModuleDay.objects.filter(restaurant=shop.r).count() == 5
    charging.note_days(shop.r, date(2026, 11, 28))
    assert ModuleDay.objects.filter(restaurant=shop.r).count() == 5 + 8


def test_an_unpaid_bill_stays_whole_and_the_next_money_pays_the_oldest():
    shop = _shop(balance=100)
    _live(shop, date(2026, 11, 1), date(2027, 1, 1))
    assert _wallet(shop).balance == 100 and shop.r.outstanding_amount == D("703.28")
    assert (shop.r.account_status, shop.r.grace_months_used) == ("payment_due", 2)
    apply_top_up(shop.r, D(300))
    assert _wallet(shop).balance == D("48.36") and shop.r.outstanding_amount == D("351.64")
    apply_top_up(shop.r, D(400))
    shop.r.refresh_from_db()
    assert _wallet(shop).balance == D("96.72") and shop.r.account_status == "active"
    assert sum(t.amount for t in WalletTransaction.objects.filter(restaurant=shop.r, entry_type="usage_debit")) == D("-703.28")


def test_three_unpaid_months_schedule_the_account_for_deletion():
    shop = _shop()
    _live(shop, date(2026, 11, 1), date(2027, 2, 1))
    assert shop.r.account_status == "scheduled_for_deletion" and shop.r.grace_months_used == 3


def test_a_restaurant_from_before_is_charged_from_today_and_the_owner_cannot_charge():
    shop = _shop(balance=500)
    Wallet.objects.update(billing_from=None)
    assert daily_charges() == 1 and daily_charges() == 1
    assert _wallet(shop).billing_from == charging.timezone.localdate() and _wallet(shop).balance == 500
    assert not UsageTransaction.objects.exists()
    assert shop.api.post(f"{API}/billing/usage/run/").status_code == 404


def test_the_wallet_shows_what_is_really_left():
    shop = _shop(balance=1000)
    today = charging.timezone.localdate()
    Wallet.objects.filter(restaurant=shop.r).update(billing_from=today)
    charging.note_days(shop.r)
    data = shop.api.get(WALLET).data
    assert data["so_far"] == {"subtotal": D("9.93"), "tax": D("1.79"), "total": D("11.72")}
    assert data["left"] == D("988.28") and data["days_left"] == 84 and data["monthly_with_tax"] == D("351.64")


class Razorpay:
    def __init__(self):
        self.payments = {}
        self.order = SimpleNamespace(create=lambda body: {"id": "order_1", **body})
        self.payment = SimpleNamespace(fetch=self.payments.__getitem__)


@pytest.fixture
def pay(settings):
    settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET, settings.RAZORPAY_WEBHOOK_SECRET = "id", "secret", "hook"
    fake = Razorpay()
    with patch("apps.billing.payments.client", lambda: fake):
        yield fake


def _paid(**changes):
    return {"id": "pay_1", "order_id": "order_1", "status": "captured", "amount": 50000, "currency": "INR", **changes}


def _verify(shop, secret="secret"):
    sign = hmac.new(secret.encode(), b"order_1|pay_1", hashlib.sha256).hexdigest()
    body = {"razorpay_order_id": "order_1", "razorpay_payment_id": "pay_1", "razorpay_signature": sign}
    return shop.api.post(f"{WALLET}verify/", body, format="json")


def _hook(payment, secret="hook"):
    raw = json.dumps({"payload": {"payment": {"entity": payment}}}).encode()
    sign = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return APIClient().generic("POST", f"{API}/webhooks/razorpay/", raw, content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=sign)


def test_money_is_added_once_whoever_tells_us_first(pay):
    shop = _shop()
    assert shop.api.post(f"{WALLET}top-up/", {"amount": 500}, format="json").data["order_id"] == "order_1"
    pay.payments["pay_1"] = _paid()
    assert _verify(shop, "wrong").status_code == 400 and _wallet(shop).balance == 0
    assert _verify(shop).data == {"balance": D(500), "paid": True}
    assert _hook(_paid()).status_code == 200 and _verify(shop).data["paid"] is True
    assert _wallet(shop).balance == 500


@pytest.mark.parametrize("wrong", [{"status": "failed"}, {"status": "authorized"}, {"amount": 100}, {"currency": "USD"}, {"order_id": "order_2"}])
def test_money_that_did_not_arrive_is_not_added(pay, wrong):
    shop = _shop()
    RazorpayOrder.objects.create(restaurant=shop.r, amount=500, razorpay_order_id="order_1")
    pay.payments["pay_1"] = _paid(**wrong)
    assert _verify(shop).data["paid"] is False
    assert _hook({**_paid(**wrong), "notes": {"restaurant_id": str(shop.r.id)}}).status_code == 200
    assert _wallet(shop).balance == 0


def test_without_online_payment_nobody_gets_free_money(settings):
    settings.RAZORPAY_KEY_ID = settings.RAZORPAY_KEY_SECRET = ""
    shop = _shop()
    assert shop.api.post(f"{WALLET}top-up/", {"amount": 500}, format="json").status_code == 503
    for amount in (198, "x", -5, "NaN"):
        assert shop.api.post(f"{WALLET}top-up/", {"amount": amount}, format="json").status_code == 400
    assert _wallet(shop).balance == 0


def test_another_restaurants_order_cannot_be_claimed(pay):
    one, two = _shop("One"), _shop("Two")
    RazorpayOrder.objects.create(restaurant=one.r, amount=500, razorpay_order_id="order_1")
    pay.payments["pay_1"] = _paid()
    assert _verify(two).status_code == 400 and _wallet(one).balance == _wallet(two).balance == 0


def test_a_price_set_by_hand_stays_until_the_command_is_applied(capsys):
    listed = {code: price for code, _, _, price in CATALOG_MODULES}["orders"]
    _shop("One")
    CatalogModule.objects.filter(code="orders").update(monthly_price=799)
    _shop("Two")
    call_command("set_module_prices")
    assert CatalogModule.objects.get(code="orders").monthly_price == 799 and f"799.00 -> {listed}" in capsys.readouterr().out
    call_command("set_module_prices", apply=True)
    assert CatalogModule.objects.get(code="orders").monthly_price == listed
