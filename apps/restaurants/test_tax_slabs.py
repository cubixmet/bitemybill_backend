"""GST slabs: each restaurant's own list, the usual rate, and what they do to bills."""

from decimal import Decimal as D

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from apps.audit.models import AuditLog
from apps.inventory.test_stock_flow import _client, _order, _shop
from apps.menu.models import MenuItem
from apps.orders.models import Order
from apps.restaurants.models import Restaurant, RestaurantMembership, Role, TaxSlab

URL = "/api/v1/restaurants/current/gst-slabs/"
pytestmark = pytest.mark.django_db


@pytest.fixture
def shop():
    return _shop()


def _slabs(s):
    return {row["rate"]: row for row in s.api.get(URL).data}


def _bill_for(s, *lines):
    s.restaurant = Restaurant.objects.get(pk=s.restaurant.pk)  # with its settings as they are now
    return _order(s, *lines)


def _add(s, rate, **extra):
    return s.api.post(URL, {"rate": rate, **extra}, format="json")


def _tax(s, dish, rate):
    return s.api.patch(f"/api/v1/menu/items/{dish.id}/", {"tax_rate": rate}, format="json")


def test_every_restaurant_starts_with_its_own_five_percent_slab(shop):
    other = _shop("Other place")
    assert [(r["name"], r["is_default"]) for r in _slabs(shop).values()] == [("GST 5%", True)]
    assert _add(shop, "18").status_code == 201
    assert set(_slabs(shop)) == {"5.00", "18.00"}
    assert set(_slabs(other)) == {"5.00"}
    theirs = _slabs(other)["5.00"]["id"]
    assert shop.api.patch(f"{URL}{theirs}/", {"rate": "9"}, format="json").status_code == 404
    assert shop.api.delete(f"{URL}{theirs}/").status_code == 404


@pytest.mark.parametrize("rate", ["5", "-1", "101", "abc", ""])
def test_bad_or_repeated_rates_are_refused(shop, rate):
    assert _add(shop, rate).status_code == 400


def test_a_bill_with_several_slabs(shop):
    """₹100 at 5% and ₹40 at 18% and ₹15 at 0%, with ₹15.50 off, shared by price."""
    for rate in ("18", "0"):
        _add(shop, rate)
    assert _tax(shop, shop.bottle, "18").status_code == 200
    assert _tax(shop, shop.tea, "0").status_code == 200
    body = {
        "order_type": "takeaway",
        "discount": "15.50",
        "items": [
            {"menu_item": str(d.id), "name": d.name, "unit_price": "1", "quantity": q}
            for d, q in ((shop.meal, 1), (shop.bottle, 2), (shop.tea, 1))
        ],
    }
    bill = shop.api.post("/api/v1/orders/", body, format="json").data
    rows = {D(r["rate"]): (D(r["taxable"]), D(r["tax"])) for r in bill["tax_lines"]}
    assert rows == {D("0"): (D("13.50"), D("0")), D("5"): (D("90"), D("4.50")), D("18"): (D("36"), D("6.48"))}
    assert (D(bill["tax"]), D(bill["total"])) == (D("10.98"), D("150.48"))


def test_changing_a_slab_moves_its_dishes_and_leaves_old_bills(shop):
    _add(shop, "12")
    _tax(shop, shop.bottle, "12")
    old = _order(shop, (shop.bottle, 5), (shop.meal, 1))
    assert old.tax == D("17.00")  # 12 + 5
    assert shop.api.patch(f"{URL}{_slabs(shop)['12.00']['id']}/", {"rate": "18"}, format="json").status_code == 200
    assert shop.api.patch(f"{URL}{_slabs(shop)['5.00']['id']}/", {"rate": "6"}, format="json").status_code == 200
    slabs = _slabs(shop)
    assert (slabs["18.00"]["name"], slabs["18.00"]["dishes"]) == ("GST 18%", 1)
    assert slabs["6.00"]["is_default"]
    assert _bill_for(shop, (shop.bottle, 5), (shop.meal, 1)).tax == D("24.00")  # 18 + 6
    assert Order.objects.get(pk=old.pk).tax == D("17.00")


def test_default_slab_and_removal(shop):
    _add(shop, "18")
    _tax(shop, shop.bottle, "18")
    five, high = _slabs(shop)["5.00"]["id"], _slabs(shop)["18.00"]["id"]
    assert "usual" in shop.api.delete(f"{URL}{five}/").data["detail"]
    assert "1 dish uses" in shop.api.delete(f"{URL}{high}/").data["detail"]
    assert shop.api.post(f"{URL}{high}/make-default/").data["is_default"] is True
    assert _bill_for(shop, (shop.meal, 1)).tax == D("18.00")
    assert shop.api.delete(f"{URL}{five}/").status_code == 204
    assert AuditLog.objects.filter(restaurant=shop.restaurant, action="tax_slab.made_default").count() == 1
    # The old settings field still works, and never points at a rate with no slab.
    shop.api.patch("/api/v1/restaurants/current/settings/", {"tax_rate": "12"}, format="json")
    assert _slabs(shop)["12.00"]["is_default"]


def test_a_dish_needs_a_slab_that_exists(shop):
    assert _tax(shop, shop.tea, "28").status_code == 400
    assert _tax(shop, shop.tea, None).status_code == 200
    MenuItem.objects.filter(pk=shop.tea.pk).update(tax_rate=28)  # typed in before slabs existed
    res = shop.api.patch(f"/api/v1/menu/items/{shop.tea.id}/", {"tax_rate": "28", "price": "16"}, format="json")
    assert res.status_code == 200


def test_only_people_with_settings_access_manage_slabs(shop):
    for code, allowed in (("manager", None), ("cashier", False), ("waiter", False)):
        user = get_user_model().objects.create_user(email=f"{code}@t.com", password="demo1234", user_kind="staff")
        member = RestaurantMembership.objects.create(user=user, restaurant=shop.restaurant, role=Role.objects.get(code=code))
        expected = member.has_permission("settings", "Create") if allowed is None else allowed
        res = _client(user, shop.restaurant).post(URL, {"rate": "7"}, format="json")
        assert (res.status_code == 201) is expected
        TaxSlab.objects.filter(rate=7).delete()


def test_old_restaurants_get_their_slabs(shop, capsys):
    TaxSlab.objects.all().delete()
    MenuItem.objects.filter(pk=shop.tea.pk).update(tax_rate=12)
    call_command("create_gst_slabs")
    call_command("create_gst_slabs")
    assert set(_slabs(shop)) == {"5.00", "12.00"}
    assert "0 GST slabs added" in capsys.readouterr().out
