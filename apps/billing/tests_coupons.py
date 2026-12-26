from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.billing.charging import with_tax
from apps.billing.models import BillingCoupon, CouponRedemption, Wallet
from apps.billing.services import monthly_usage_total, provision_restaurant, redeem_coupon

User = get_user_model()
pytestmark = pytest.mark.django_db


def _user(email, kind="staff"):
    return User.objects.create_user(email=email, password="demo1234", user_kind=kind, display_name=email)


def test_welcome_coupon_credits_one_month_of_enabled():
    owner = _user("welcome@test.com")
    restaurant = provision_restaurant(owner=owner, name="Welcome Cafe")
    wallet = Wallet.objects.get(restaurant=restaurant)
    total, _ = monthly_usage_total(restaurant)
    assert total > 0
    assert wallet.balance == with_tax(total)
    assert CouponRedemption.objects.filter(restaurant=restaurant, coupon__code="WELCOME1MO").exists()


def test_welcome_coupon_with_selected_modules():
    owner = _user("mods@test.com")
    restaurant = provision_restaurant(
        owner=owner,
        name="Select Cafe",
        modules=["orders-pos", "expenses", "accounting"],
    )
    codes = set(
        restaurant.enabled_modules.filter(enabled=True).values_list("module__code", flat=True)
    )
    assert "orders" in codes
    assert "expenses" in codes
    assert "accounting" in codes
    assert "todos" in codes
    wallet = Wallet.objects.get(restaurant=restaurant)
    total, _ = monthly_usage_total(restaurant)
    assert wallet.balance == with_tax(total)


def test_coupon_cannot_be_redeemed_twice():
    owner = _user("twice@test.com")
    restaurant = provision_restaurant(owner=owner, name="Twice Cafe")
    with pytest.raises(ValidationError, match="already redeemed"):
        redeem_coupon(restaurant, "WELCOME1MO", user=owner)


def test_fixed_coupon_redeem():
    owner = _user("fixed@test.com")
    restaurant = provision_restaurant(owner=owner, name="Fixed Cafe")
    BillingCoupon.objects.create(
        code="FLAT500",
        name="Flat 500",
        kind=BillingCoupon.Kind.FIXED,
        fixed_amount=Decimal("500"),
        months=1,
        is_active=True,
    )
    before = Wallet.objects.get(restaurant=restaurant).balance
    result = redeem_coupon(restaurant, "flat500", user=owner)
    assert result["amount"] == Decimal("500")
    assert Wallet.objects.get(restaurant=restaurant).balance == before + Decimal("500")


def test_restaurant_coupon_redeem_api():
    owner = _user("api@test.com")
    restaurant = provision_restaurant(owner=owner, name="API Cafe")
    BillingCoupon.objects.create(
        code="BONUS100",
        kind=BillingCoupon.Kind.FIXED,
        fixed_amount=Decimal("100"),
        is_active=True,
    )
    client = APIClient()
    token = client.post(
        "/api/v1/auth/login/",
        {"identifier": "api@test.com", "password": "demo1234"},
        format="json",
    ).data["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_RESTAURANT_ID=str(restaurant.id))
    res = client.post("/api/v1/billing/coupons/redeem/", {"code": "BONUS100"}, format="json")
    assert res.status_code == 200
    assert Decimal(str(res.data["amount"])) == Decimal("100")


def test_admin_grant_credit():
    owner = _user("grant-owner@test.com")
    restaurant = provision_restaurant(owner=owner, name="Grant Cafe")
    admin = _user("admin@test.com", kind="platform")
    before = Wallet.objects.get(restaurant=restaurant).balance
    client = APIClient()
    token = client.post(
        "/api/v1/auth/login/",
        {"identifier": "admin@test.com", "password": "demo1234"},
        format="json",
    ).data["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    res = client.post(
        "/api/v1/admin-api/wallets/grant/",
        {"restaurant_id": str(restaurant.id), "amount": "250", "note": "promo"},
        format="json",
    )
    assert res.status_code == 200
    assert Wallet.objects.get(restaurant=restaurant).balance == before + Decimal("250")


def test_admin_grant_forbidden_for_staff():
    owner = _user("nogrant@test.com")
    restaurant = provision_restaurant(owner=owner, name="No Grant")
    client = APIClient()
    token = client.post(
        "/api/v1/auth/login/",
        {"identifier": "nogrant@test.com", "password": "demo1234"},
        format="json",
    ).data["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    res = client.post(
        "/api/v1/admin-api/wallets/grant/",
        {"restaurant_id": str(restaurant.id), "amount": "100"},
        format="json",
    )
    assert res.status_code == 403


def test_fulfill_setup_request_provisions_and_credits():
    from apps.billing.models import SetupRequest
    from apps.billing.services import fulfill_setup_request

    lead = SetupRequest.objects.create(
        restaurant_name="Fulfill Cafe",
        owner_name="Owner",
        phone="9000000000",
        email="fulfill@test.com",
        module_codes=["orders", "tables"],
        monthly_total=Decimal("1098"),
        kind="setup",
    )
    result = fulfill_setup_request(lead, send_invite=False)
    assert result["created_user"] is True
    assert result["created_restaurant"] is True
    wallet = Wallet.objects.get(restaurant=result["restaurant"])
    total, _ = monthly_usage_total(result["restaurant"])
    assert wallet.balance == with_tax(total)
    assert total > 0


def test_admin_create_and_list_coupons():
    admin = _user("coupon-admin@test.com", kind="platform")
    client = APIClient()
    token = client.post(
        "/api/v1/auth/login/",
        {"identifier": "coupon-admin@test.com", "password": "demo1234"},
        format="json",
    ).data["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    created = client.post(
        "/api/v1/admin-api/coupons/",
        {
            "code": "LAUNCH2MO",
            "name": "Launch 2 months",
            "kind": "months_of_enabled",
            "months": 2,
        },
        format="json",
    )
    assert created.status_code == 201
    listed = client.get("/api/v1/admin-api/coupons/")
    assert listed.status_code == 200
    codes = {c["code"] for c in listed.data}
    assert "WELCOME1MO" in codes
    assert "LAUNCH2MO" in codes
    patched = client.patch(
        "/api/v1/admin-api/coupons/LAUNCH2MO/",
        {"is_active": False},
        format="json",
    )
    assert patched.status_code == 200
    assert patched.data["is_active"] is False
