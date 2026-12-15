"""Points earned and rewards used, through the API, with the bill and the ledger checked each time."""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.db.models import Sum
from django.utils import timezone

from apps.accounting.test_money_flow import API, _net
from apps.accounting.test_people_and_bills import _as, _get, _post
from apps.customers.models import RestaurantCustomer
from apps.loyalty.models import LoyaltyLedger, LoyaltyProgram, RewardRedemption
from apps.meal_plans.test_meal_plans import _setup
from apps.menu.models import MenuCategory
from apps.orders.models import Order

pytestmark = pytest.mark.django_db


@pytest.fixture
def shop():
    s = _setup("Rewards One")
    s.program = LoyaltyProgram.objects.create(restaurant=s.restaurant, name="Points")
    s.customer.points_balance = 100
    s.customer.save()
    return s


def _balance(s):
    return RestaurantCustomer.objects.get(pk=s.customer.pk).points_balance


def _reward(s, **extra):
    body = {"title": "₹30 off", "kind": "discount", "points_cost": "50", "discount_amount": "30", **extra}
    return _post(s, "/loyalty/rewards/", body)


def _line(s, qty):
    return {"menu_item": str(s.meal.id), "name": "Meals", "unit_price": "100", "quantity": qty}


def _buy(s, reward=None, api=None, qty=2, **extra):
    body = {"order_type": "dine_in", "customer": str(s.customer.id), **extra}
    body["items"] = [_line(s, qty)]
    if reward:
        body["reward"] = reward["id"]
    return (api or s.api).post(f"{API}/orders/", body, format="json")


def _finish(s, order):
    _post(s, f"/orders/{order['id']}/collect_payment/", {"method": "Cash"})
    _post(s, f"/orders/{order['id']}/transition/", {"status": "completed"})


def test_a_reward_lowers_the_bill_and_takes_the_points_once(shop):
    reward = _reward(shop)
    res = _buy(shop, reward)
    assert res.status_code == 201, res.data
    assert D(res.data["discount"]) == 30 and D(res.data["total"]) == D("178.50"), "170 + 5% GST"
    assert _balance(shop) == 50
    used = RewardRedemption.objects.get()
    assert (used.status, used.amount, str(used.order_id)) == ("applied", 30, res.data["id"])
    _finish(shop, res.data)
    assert _balance(shop) == 51, "₹178.50 earns 1 point, not 2"
    assert -_net(shop)["4100"] == 170
    summary = _get(shop, "/loyalty/summary/")
    assert (summary["earned"], summary["redeemed"], summary["discount_given"]) == (1, 50, 30)


def test_cancelling_returns_the_points_and_takes_back_what_was_earned(shop):
    order = _buy(shop, _reward(shop)).data
    _finish(shop, order)
    _post(shop, f"/orders/{order['id']}/cancel/")
    _post(shop, f"/orders/{order['id']}/cancel/")
    assert _balance(shop) == 100
    assert LoyaltyLedger.objects.aggregate(s=Sum("points"))["s"] == 0
    assert RewardRedemption.objects.get().status == "returned"


def test_a_reward_redeemed_earlier_is_used_without_paying_twice(shop):
    reward = _reward(shop)
    _post(shop, "/loyalty/redeem/", {"customer": str(shop.customer.id), "reward": reward["id"]})
    assert _balance(shop) == 50
    card = _get(shop, f"/loyalty/options/?customer={shop.customer.id}")["rewards"][0]
    assert card["held"] == 1 and card["problem"] == ""
    assert _buy(shop, reward).status_code == 201
    assert _balance(shop) == 50 and RewardRedemption.objects.count() == 1


@pytest.mark.parametrize(
    "rules, order",
    [
        ({"points_cost": "101"}, {}),
        ({"min_order": "201"}, {}),
        ({"eligible_order_types": ["takeaway"]}, {}),
        ({"expires_at": (timezone.now() - timedelta(days=1)).isoformat()}, {}),
        ({"is_active": False}, {}),
        ({}, {"customer": None}),
        ({}, {"discount": "200"}),
    ],
)
def test_a_reward_that_does_not_fit_saves_nothing(shop, rules, order):
    body = {k: v for k, v in order.items() if v is not None}
    reward = _reward(shop, **rules)
    if "customer" in order:
        res = shop.api.post(
            f"{API}/orders/",
            {"order_type": "dine_in", "reward": reward["id"], "items": [_line(shop, 2)]},
            format="json",
        )
    else:
        res = _buy(shop, reward, **body)
    assert res.status_code == 400 and not {"items", "order_type"} & set(res.data), res.data
    assert _balance(shop) == 100
    assert not RewardRedemption.objects.exists() and not Order.objects.exists()


def test_limit_for_each_customer(shop):
    reward = _reward(shop, usage_limit=1)
    assert _buy(shop, reward).status_code == 201
    assert _buy(shop, reward).status_code == 400
    assert "as many times" in _get(shop, f"/loyalty/options/?customer={shop.customer.id}")["rewards"][0]["problem"]


def test_percentage_and_free_dish(shop):
    share = _reward(shop, title="Half", discount_kind="percent", discount_amount="50", max_discount="40", points_cost="10")
    assert D(_buy(shop, share, qty=1).data["discount"]) == 40, "50 is capped at 40"
    assert D(_buy(shop, share, qty="0.5").data["discount"]) == 25
    tea = _reward(shop, title="Free tea", kind="free_item", menu_item=str(shop.tea.id), points_cost="10")
    assert "Add Tea" in str(_buy(shop, tea).data)
    free = _reward(shop, title="Free meal", kind="free_item", menu_item=str(shop.meal.id), points_cost="10")
    assert D(_buy(shop, free).data["discount"]) == 100, "one of the two plates"


def test_rules_give_extra_points(shop):
    mains = MenuCategory.objects.create(restaurant=shop.restaurant, name="Mains")
    shop.meal.categories.add(mains)
    program = str(shop.program.id)
    for rule in (
        {"kind": "menu_item", "menu_item": str(shop.meal.id), "points": "5"},
        {"kind": "category", "category": str(mains.id), "points": "2"},
        {"kind": "campaign", "multiplier": "3"},
    ):
        _post(shop, "/loyalty/rules/", {"program": program, **rule})
    _finish(shop, _buy(shop).data)  # ₹210: 2 × 3 = 6, then 2 plates × 7
    assert _balance(shop) == 120
    bad = shop.api.post(f"{API}/loyalty/rules/", {"program": program, "kind": "menu_item", "points": "5"}, format="json")
    assert bad.status_code == 400


def test_reward_forms_are_checked(shop):
    for extra in ({"discount_amount": "0"}, {"discount_kind": "percent", "discount_amount": "101"}, {"kind": "free_item"}):
        body = {"title": "x", "kind": "discount", "points_cost": "5", "discount_amount": "5", **extra}
        assert shop.api.post(f"{API}/loyalty/rewards/", body, format="json").status_code == 400, extra
    reward = _reward(shop)
    _buy(shop, reward)
    assert shop.api.delete(f"{API}/loyalty/rewards/{reward['id']}/").status_code == 400
    other = _setup("Rewards Two")
    assert _buy(other, reward).status_code == 400
    assert other.api.get(f"{API}/loyalty/options/?customer={shop.customer.id}").status_code == 404


def test_cashier_can_use_rewards_but_not_change_them(shop):
    cashier = _as(shop, "cashier")
    assert _buy(shop, _reward(shop), api=cashier).status_code == 201
    assert cashier.post(f"{API}/loyalty/rewards/", {}, format="json").status_code == 403


def test_customer_app_uses_the_same_reward(shop):
    from rest_framework.test import APIClient

    from apps.accounts.models import User

    reward = _reward(shop, discount_kind="percent", discount_amount="10")
    guest = User.objects.create_user(email="guest@example.com", password="x")
    shop.customer.user, shop.customer.phone = guest, guest.phone or guest.email
    shop.customer.save()
    app = APIClient()
    app.force_authenticate(guest)
    slug = f"{API}/storefront/{shop.restaurant.slug}"
    assert app.get(f"{slug}/loyalty/").data["rewards"][0]["discount_kind"] == "percent"
    assert app.post(f"{slug}/loyalty/redeem/", {"reward": reward["id"]}, format="json").status_code == 201
    mine = app.get(f"{slug}/loyalty/me/").data
    assert mine["points_balance"] == 50 and mine["rewards"][0]["held"] == 1
    body = {"order_type": "dine_in", "discount": "150", "reward": reward["id"]}
    body["items"] = [_line(shop, 2)]
    order = app.post(f"{slug}/checkout/", body, format="json")
    assert order.status_code == 201, order.data
    assert D(order.data["discount"]) == 20, "only the reward, not the amount the customer sent"
