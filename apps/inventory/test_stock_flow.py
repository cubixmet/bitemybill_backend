"""Stock from purchase to sale: units, recipes, combos, cancellations, returns and wastage."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal as D
from importlib import import_module
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.audit.models import AuditLog
from apps.billing.services import provision_restaurant
from apps.inventory.models import InventoryItem, InventoryLedger, PurchaseOrder, StockReturn, Supplier, Unit
from apps.inventory.units import UnitBook
from apps.menu.models import MenuItem
from apps.notifications.models import Notification
from apps.orders.models import KitchenTicket, Order, OrderItem
from apps.orders.services import collect_payment, create_order, send_kot
from apps.production.models import ProductionBatch, Recipe
from apps.restaurants.models import Permission, RestaurantMembership, Role

User = get_user_model()
pytestmark = pytest.mark.django_db


def _client(user, restaurant):
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}", HTTP_X_RESTAURANT_ID=str(restaurant.id)
    )
    return client


def _units():
    # Threaded tests empty the tables, including the units a migration adds.
    for code, name, kind, base in import_module(
        "apps.inventory.migrations.0006_backfill_dates_and_opening_stock"
    ).STANDARD_UNITS:
        Unit.objects.get_or_create(code=code, defaults={"name": name, "kind": kind, "to_base": base})


def _shop(name="Stock Lab"):
    _units()
    owner = User.objects.create_user(email=f"{name.replace(' ', '')}@test.com", password="demo1234", user_kind="staff")
    restaurant = provision_restaurant(owner=owner, name=name)
    s = SimpleNamespace(owner=owner, restaurant=restaurant, api=_client(owner, restaurant))
    s.rice = _item(s, "Rice", "kg", "10", "60")
    s.oil = _item(s, "Oil", "l", "5", "200")
    s.water = _item(s, "Water bottle", "pcs", "24", "10")
    # One recipe makes 10 plates from 2 kg of rice (0.2 kg lost) and 100 ml of oil: ₹140.
    s.recipe = Recipe.objects.create(restaurant=restaurant, name="Rice base", yield_qty=10, yield_unit="Plates", prep_type="Made to Order")
    s.recipe.ingredients.create(inventory_item=s.rice, quantity=2, unit_code="kg", wastage_qty=D("0.2"), wastage_note="trimming")
    s.recipe.ingredients.create(inventory_item=s.oil, quantity=100, unit_code="ml")
    s.meal = MenuItem.objects.create(restaurant=restaurant, name="Meals", price=100, recipe=s.recipe)
    s.bottle = MenuItem.objects.create(restaurant=restaurant, name="Water", price=20, stock_item=s.water)
    s.tea = MenuItem.objects.create(restaurant=restaurant, name="Tea", price=15)
    return s


def _item(s, name, unit, quantity, cost, **extra):
    body = {"name": name, "unit": str(Unit.objects.get(code=unit).id), "cost": cost, "opening_quantity": quantity, **extra}
    res = s.api.post("/api/v1/inventory/items/", body, format="json")
    assert res.status_code == 201, res.data
    return InventoryItem.objects.get(pk=res.data["id"])


@pytest.fixture
def shop():
    return _shop()


def _order(s, *lines):
    rows = [{"menu_item": str(dish.id), "quantity": qty} for dish, qty in lines]
    return create_order(restaurant=s.restaurant, user=s.owner, data={"order_type": "takeaway", "items": rows})


def _stock(item):
    item.refresh_from_db()
    recorded = sum(InventoryLedger.objects.filter(item=item).values_list("quantity", flat=True))
    assert item.quantity == recorded, "stock on hand must always equal its history"
    return item.quantity


def _combo(s, price="110"):
    body = {
        "name": "Lunch combo",
        "price": price,
        "is_combo": True,
        "components": [{"item": str(s.meal.id), "quantity": "2"}, {"item": str(s.bottle.id), "quantity": "1"}],
    }
    return s.api.post("/api/v1/menu/items/", body, format="json")


# --- units -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "quantity,unit,expected", [("500", "g", "0.5"), ("500", "GMS", "0.5"), ("2", "kg", "2"), ("2", "Kilograms", "2"), ("3", "", "3")]
)
def test_compatible_units_convert(shop, quantity, unit, expected):
    assert UnitBook().convert(D(quantity), unit, shop.rice) == D(expected)


@pytest.mark.parametrize("unit", ["pcs", "ml", "handful"])
def test_incompatible_and_unknown_units_are_refused(shop, unit):
    with pytest.raises(ValueError):
        UnitBook().convert(D("2"), unit, shop.rice)
    line = {"inventory_item": str(shop.rice.id), "quantity": "2", "unit_code": unit}
    res = shop.api.post("/api/v1/production/recipes/", {"name": "Bad", "ingredients": [line]}, format="json")
    assert res.status_code == 400


def test_bag_purchase_adds_kg_and_cost_per_kg(shop):
    url = f"/api/v1/inventory/items/{shop.rice.id}/"
    assert shop.api.patch(url, {"packs": [{"code": "bag", "factor": "25"}]}, format="json").data["packs"][0]["code"] == "bag"
    supplier = Supplier.objects.create(restaurant=shop.restaurant, name="Nila")
    lines = [{"item": str(shop.rice.id), "quantity": "2", "unit_code": "bag", "unit_cost": "1250"}]
    po = shop.api.post("/api/v1/inventory/purchases/", {"supplier": str(supplier.id), "lines": lines}, format="json")
    assert po.status_code == 201, po.data
    assert D(str(po.data["total"])) == D("2500")
    # A later change to the pack must not change a bill already written.
    shop.api.patch(url, {"packs": [{"code": "bag", "factor": "50"}]}, format="json")
    assert shop.api.post(f"/api/v1/inventory/purchases/{po.data['id']}/receive/").status_code == 200
    assert _stock(shop.rice) == D("60")
    assert shop.rice.cost == D("50")


def test_cheap_gram_keeps_its_cost(shop):
    salt = _item(shop, "Salt", "g", "1000", "0.024")
    assert InventoryLedger.objects.get(item=salt).amount == D("24.00")


def test_pack_cannot_redefine_a_standard_unit(shop):
    res = shop.api.patch(f"/api/v1/inventory/items/{shop.rice.id}/", {"packs": [{"code": "g", "factor": "5"}]}, format="json")
    assert res.status_code == 400


def test_unit_is_fixed_once_there_is_history(shop):
    gram = str(Unit.objects.get(code="g").id)
    assert shop.api.patch(f"/api/v1/inventory/items/{shop.rice.id}/", {"unit": gram}, format="json").status_code == 400


# --- sales ---------------------------------------------------------------------------------------


def test_sale_takes_ingredients_once_whatever_is_pressed(shop):
    order = _order(shop, (shop.meal, 5), (shop.bottle, 2), (shop.tea, 1))
    assert _stock(shop.rice) == 10, "an order not yet sent must not move stock"
    send_kot(order, shop.owner)
    send_kot(order, shop.owner)
    collect_payment(order, "Cash")
    assert (_stock(shop.rice), _stock(shop.oil), _stock(shop.water)) == (D("9"), D("4.95"), D("22"))
    costs = dict(order.items.values_list("name", "food_cost"))
    assert costs == {"Meals": D("70.00"), "Water": D("20.00"), "Tea": None}
    used = InventoryLedger.objects.filter(source_type="orderitem", item=shop.rice)
    assert {(u.entry_type, u.quantity) for u in used} == {("sales_consumption", D("-0.9")), ("waste", D("-0.1"))}


def _recipe_call(s, method="patch", api=None, pk=None, **body):
    url = "/api/v1/production/recipes/" + ("" if method == "post" else f"{pk or s.recipe.pk}/")
    return getattr(api or s.api, method)(url, body, format="json")


def test_dishes_are_connected_from_the_recipe_and_then_take_stock(shop):
    """A dish nobody connected sells without moving stock. Connecting it from the recipe is enough."""
    send_kot(_order(shop, (shop.tea, 10)))
    assert _stock(shop.rice) == 10
    rows = [{"item": str(shop.tea.pk), "portion": "0.5"}, {"item": str(shop.bottle.pk)}]
    res = _recipe_call(shop, dishes=rows)
    assert res.status_code == 200, res.data
    assert {d["name"]: d["portion"] for d in res.data["dishes"]} == {"Tea": D("0.5"), "Water": D("1")}
    for dish in (shop.tea, shop.bottle, shop.meal):
        dish.refresh_from_db()
    assert shop.meal.recipe is None, "a dish left out is no longer made from the recipe"
    assert shop.bottle.stock_item is None, "one source of stock for each dish"
    send_kot(_order(shop, (shop.tea, 10), (shop.meal, 5)))
    assert _stock(shop.rice) == 9
    logged = set(AuditLog.objects.filter(label="Rice base").values_list("action", flat=True))
    assert {"recipe.dishes_connected", "recipe.updated"} <= logged
    # Saving other parts of the recipe leaves the connections alone.
    assert len(_recipe_call(shop, name="Rice").data["dishes"]) == 2


def test_connecting_dishes_has_limits(shop):
    combo = _combo(shop).data["id"]
    other = _shop("Stock Lab Two")
    for item in (combo, str(other.tea.pk)):
        assert _recipe_call(shop, dishes=[{"item": item}]).status_code == 400
    assert _recipe_call(shop, dishes=[{"item": str(shop.tea.pk)}] * 2).status_code == 400
    assert _recipe_call(shop, dishes=[{"item": str(shop.tea.pk), "portion": "0"}]).status_code == 400
    cook = User.objects.create_user(email="cook@test.com", password="demo1234", user_kind="staff")
    role = Role.objects.create(code="cook", name="Cook")
    role.permissions.add(*Permission.objects.filter(scope="recipes"))
    RestaurantMembership.objects.create(user=cook, restaurant=shop.restaurant, role=role)
    api = _client(cook, shop.restaurant)
    assert _recipe_call(shop, api=api, dishes=[]).status_code == 400, "connecting changes the menu"
    assert _recipe_call(shop, api=api, steps=["Boil"]).status_code == 200
    shop.meal.refresh_from_db()
    assert shop.meal.recipe == shop.recipe


def test_cooking_steps_are_kept_in_order(shop):
    res = _recipe_call(shop, steps=["  Wash the rice ", "", "Boil for 20 minutes", "Drain"])
    assert res.data["steps"] == ["Wash the rice", "Boil for 20 minutes", "Drain"]
    for bad in ("Boil", [{"text": "Boil"}], ["x" * 1001], ["Boil"] * 61):
        assert _recipe_call(shop, steps=bad).status_code == 400


def test_a_made_to_order_recipe_is_not_also_produced_in_batches(shop):
    body = {"recipe": str(shop.recipe.pk), "product_name": "Rice base", "planned_qty": "10"}
    assert shop.api.post("/api/v1/production/batches/", body, format="json").status_code == 400
    assert _recipe_call(shop, prep_type="Pre-prepared").status_code == 200
    batch = shop.api.post("/api/v1/production/batches/", body, format="json")
    assert batch.status_code == 201, batch.data
    shop.api.post(f"/api/v1/production/batches/{batch.data['id']}/complete/")
    assert _recipe_call(shop, "get").data["ready_stock"]["quantity"] == 10


def test_payment_without_a_kot_takes_stock(shop):
    order = _order(shop, (shop.bottle, 1))
    collect_payment(order, "UPI")
    send_kot(order)
    assert _stock(shop.water) == 23


def test_completing_an_order_by_hand_takes_stock(shop):
    order = _order(shop, (shop.bottle, 1))
    for _ in range(2):
        res = shop.api.post(f"/api/v1/orders/{order.id}/transition/", {"status": "completed"}, format="json")
        assert res.status_code == 200
    assert _stock(shop.water) == 23


def test_food_prepared_ahead_is_taken_from_ready_stock(shop):
    shop.recipe.prep_type = "Pre-prepared"
    shop.recipe.save()
    batch = ProductionBatch.objects.create(restaurant=shop.restaurant, recipe=shop.recipe, product_name="Rice base", planned_qty=10)
    assert shop.api.post(f"/api/v1/production/batches/{batch.id}/complete/").status_code == 200
    send_kot(_order(shop, (shop.meal, 3)))
    ready = InventoryItem.objects.get(restaurant=shop.restaurant, name="Rice base")
    assert (_stock(shop.rice), _stock(ready), ready.cost) == (D("8"), D("7"), D("14"))


def test_short_sale_goes_through_and_tells_staff_once(shop):
    for _ in range(3):
        send_kot(_order(shop, (shop.bottle, 20)))
    assert _stock(shop.water) == -36
    assert Notification.objects.filter(restaurant=shop.restaurant, kind="stock_short").count() == 1


def test_short_sale_can_be_blocked(shop):
    settings = shop.restaurant.settings
    settings.block_sale_when_short = True
    settings.save()
    body = {"order_type": "takeaway", "items": [{"menu_item": str(shop.bottle.id), "name": "x", "unit_price": "1", "quantity": 25}]}
    res = shop.api.post("/api/v1/orders/", body, format="json")
    assert res.status_code == 400 and "Water bottle" in str(res.data)
    assert Order.objects.count() == 0
    body["items"][0]["quantity"] = 24
    assert shop.api.post("/api/v1/orders/", body, format="json").status_code == 201


def test_low_stock_is_reported_when_the_minimum_is_reached(shop):
    InventoryItem.objects.filter(pk=shop.water.pk).update(minimum=20)
    send_kot(_order(shop, (shop.bottle, 3)))
    assert not Notification.objects.exists()
    send_kot(_order(shop, (shop.bottle, 1)))
    send_kot(_order(shop, (shop.bottle, 1)))
    assert Notification.objects.filter(kind="stock_low").count() == 1


def test_wrong_unit_on_an_old_recipe_does_not_stop_the_sale(shop):
    shop.recipe.ingredients.update(unit_code="handful")
    order = _order(shop, (shop.meal, 1))
    send_kot(order)
    assert order.items.get().stock_status == "not_tracked"
    assert Notification.objects.filter(kind="stock_problem").count() == 1


@pytest.mark.django_db(transaction=True)
def test_simultaneous_orders_never_lose_stock():
    shop = _shop("Stock Race")
    orders = [_order(shop, (shop.meal, 1), (shop.bottle, 1)) for _ in range(6)]

    def sell(order):
        try:
            send_kot(Order.objects.get(pk=order.pk))
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(sell, orders + orders))  # each order sent twice
    assert (_stock(shop.water), _stock(shop.rice)) == (D("18"), D("8.8"))


# --- cancelling ------------------------------------------------------------------------------------


def test_cancelling_before_cooking_puts_stock_back(shop):
    order = _order(shop, (shop.meal, 5))
    send_kot(order)
    for _ in range(2):
        assert shop.api.post(f"/api/v1/orders/{order.id}/cancel/").status_code == 200
    assert (_stock(shop.rice), _stock(shop.oil)) == (10, 5)
    assert D(str(_waste_report(shop)["total_value"])) == 0


def test_cancelling_after_cooking_is_wastage(shop):
    order = _order(shop, (shop.meal, 5))
    ticket = send_kot(order)
    shop.api.patch(f"/api/v1/kitchen/{ticket.id}/", {"stage": KitchenTicket.Stage.PREPARING}, format="json")
    shop.api.post(f"/api/v1/orders/{order.id}/cancel/")
    assert (_stock(shop.rice), _stock(shop.oil)) == (D("9"), D("4.95"))
    report = _waste_report(shop)
    assert D(str(report["total_value"])) == D("70.00")  # the whole food cost, counted once
    assert "Order cancelled after cooking" in [r["name"] for r in report["by_reason"]]


def test_cancelling_an_unsent_order_moves_nothing(shop):
    order = _order(shop, (shop.meal, 5))
    shop.api.post(f"/api/v1/orders/{order.id}/cancel/")
    assert InventoryLedger.objects.filter(source_type="orderitem").count() == 0


# --- dishes and combos -----------------------------------------------------------------------------


def test_combo_uses_its_parts_once_and_costs_them(shop):
    combo = _combo(shop)
    assert combo.status_code == 201, combo.data
    # 2 meals at ₹14 + 1 water at ₹10
    assert (D(str(combo.data["food_cost"])), combo.data["cost_source"], combo.data["can_make"]) == (D("38"), "combo", 24)
    order = _order(shop, (MenuItem.objects.get(pk=combo.data["id"]), 3))
    ticket = send_kot(order)
    assert (_stock(shop.water), _stock(shop.rice)) == (D("21"), D("8.8"))
    assert {(l.name, l.quantity) for l in ticket.lines.all()} == {("Meals (Lunch combo)", 6), ("Water (Lunch combo)", 3)}
    assert order.items.get().food_cost == D("114.00")


def test_combo_is_refused_when_a_part_is_sold_out(shop):
    combo = MenuItem.objects.get(pk=_combo(shop).data["id"])
    MenuItem.objects.filter(pk=shop.bottle.pk).update(is_available=False)
    with pytest.raises(Exception, match="Water is sold out"):
        _order(shop, (combo, 1))


def test_combo_rules(shop):
    combo = _combo(shop).data
    url = "/api/v1/menu/items/"
    nested = {"name": "Nested", "price": "1", "is_combo": True, "components": [{"item": combo["id"], "quantity": "1"}]}
    assert shop.api.post(url, nested, format="json").status_code == 400
    assert shop.api.post(url, {"name": "Empty", "price": "1", "is_combo": True}, format="json").status_code == 400
    both = {"name": "Both", "price": "1", "recipe": str(shop.recipe.id), "stock_item": str(shop.water.id)}
    assert shop.api.post(url, both, format="json").status_code == 400
    assert shop.api.delete(f"{url}{shop.meal.id}/").status_code == 400, "still part of a combo"
    other = _shop("Other Lab")
    stolen = {"name": "X", "price": "1", "is_combo": True, "components": [{"item": str(shop.meal.id), "quantity": "1"}]}
    assert other.api.post(url, stolen, format="json").status_code == 400


def test_missing_cost_is_never_shown_as_zero(shop):
    rows = {r["name"]: r for r in shop.api.get("/api/v1/menu/items/").data}
    assert (rows["Tea"]["food_cost"], rows["Tea"]["cost_source"]) == (None, "missing")
    assert rows["Meals"]["food_cost"] == D("14.00")
    InventoryItem.objects.filter(pk=shop.oil.pk).update(cost=0)
    rows = {r["name"]: r for r in shop.api.get("/api/v1/menu/items/").data}
    assert rows["Meals"]["cost_source"] == "missing"
    recipe = shop.api.get("/api/v1/production/recipes/").data[0]
    assert (recipe["total_cost"], recipe["missing_costs"]) == (None, ["Oil"])


def test_customers_never_see_costs_or_stock(shop):
    _combo(shop)
    res = APIClient().get(f"/api/v1/storefront/{shop.restaurant.slug}/menu/")
    assert res.status_code == 200
    private = {"cost", "food_cost", "cost_source", "can_make", "recipe", "stock_item", "stock_qty"}
    assert len(res.data["items"]) == 4
    assert not any(private & set(item) for item in res.data["items"])


def test_menu_queries_do_not_grow_with_the_menu(shop, django_assert_max_num_queries):
    _combo(shop)
    for n in range(15):
        MenuItem.objects.create(restaurant=shop.restaurant, name=f"Meals {n}", price=100, recipe=shop.recipe)
    with django_assert_max_num_queries(24):
        shop.api.get("/api/v1/menu/items/")


# --- supplier returns ------------------------------------------------------------------------------


@pytest.fixture
def bill(shop):
    supplier = Supplier.objects.create(restaurant=shop.restaurant, name="Nila")
    lines = [{"item": str(shop.rice.id), "quantity": "20", "unit_cost": "50"}]
    body = {"supplier": str(supplier.id), "tax_rate": "5", "lines": lines}
    po = shop.api.post("/api/v1/inventory/purchases/", body, format="json").data
    shop.api.post(f"/api/v1/inventory/purchases/{po['id']}/receive/")
    return PurchaseOrder.objects.get(pk=po["id"])


def _return(shop, bill, quantity, **extra):
    body = {"purchase": str(bill.id), "item": str(shop.rice.id), "quantity": quantity, "reason": "Damaged", **extra}
    return shop.api.post("/api/v1/inventory/returns/", body, format="json")


def test_return_moves_stock_on_approval_and_debt_on_credit(shop, bill):
    ret = _return(shop, bill, "4000", unit_code="g")
    assert ret.status_code == 201, ret.data
    assert D(ret.data["value"]) == D("210.00")  # 4 kg × ₹50 + 5% tax
    assert _stock(shop.rice) == 30
    url = f"/api/v1/inventory/returns/{ret.data['id']}/"
    assert shop.api.post(url + "credit/").status_code == 400, "goods have not left yet"
    assert shop.api.post(url + "approve/").status_code == 200
    assert shop.api.post(url + "approve/").status_code == 400
    assert shop.api.post(url + "reject/").status_code == 400
    assert _stock(shop.rice) == 26
    assert shop.api.post(url + "credit/").status_code == 200
    assert shop.api.post(url + "credit/").status_code == 400
    bill.refresh_from_db()
    assert bill.pending_amount == D("840.00")
    assert D(str(shop.api.get("/api/v1/inventory/suppliers/").data[0]["outstanding"])) == D("840.00")


def test_cannot_return_more_than_was_bought(shop, bill):
    assert _return(shop, bill, "15").status_code == 201
    res = _return(shop, bill, "6")
    assert res.status_code == 400 and "Only 5 kg" in str(res.data)


def test_credit_on_a_paid_bill_is_kept(shop, bill):
    shop.api.post(f"/api/v1/inventory/purchases/{bill.id}/settle/", {"amount": "1050"}, format="json")
    ret = StockReturn.objects.get(pk=_return(shop, bill, "2").data["id"])
    for step in ("approve", "credit"):
        assert shop.api.post(f"/api/v1/inventory/returns/{ret.id}/{step}/").status_code == 200
    ret.refresh_from_db()
    bill.refresh_from_db()
    assert (ret.unused_credit, bill.pending_amount, bill.payment_status) == (D("105.00"), 0, "paid")


def test_stock_staff_raise_returns_but_managers_approve(shop, bill):
    user = User.objects.create_user(email="store@test.com", password="demo1234", user_kind="staff")
    RestaurantMembership.objects.create(user=user, restaurant=shop.restaurant, role=Role.objects.get(code="inventory"))
    store = SimpleNamespace(**{**vars(shop), "api": _client(user, shop.restaurant)})
    ret = _return(store, bill, "1")
    assert ret.status_code == 201
    assert store.api.post(f"/api/v1/inventory/returns/{ret.data['id']}/approve/").status_code == 403


# --- wastage ---------------------------------------------------------------------------------------


def _waste_report(shop, **params):
    res = shop.api.get("/api/v1/inventory/movements/waste-report/", params)
    assert res.status_code == 200, res.data
    return res.data


def _waste(shop, item, quantity, **extra):
    body = {"quantity": quantity, "waste_kind": "loss", "waste_reason": "expired", **extra}
    return shop.api.post(f"/api/v1/inventory/items/{item.id}/waste/", body, format="json")


def _approve(shop, entry=None):
    """Approve one entry, or all that wait. The owner may approve their own."""
    waiting = [entry] if entry else [row["id"] for row in shop.api.get("/api/v1/inventory/waste-entries/?status=pending").data]
    for pk in waiting:
        res = shop.api.post(f"/api/v1/inventory/waste-entries/{pk}/approve/")
        assert res.status_code == 200, res.data


def test_wastage_sent_twice_is_counted_once(shop):
    request_id = str(uuid.uuid4())
    first, again = (_waste(shop, shop.rice, "500", unit_code="g", request_id=request_id) for _ in range(2))
    assert first.data["id"] == again.data["id"]
    assert _stock(shop.rice) == D("10"), "nothing leaves before it is approved"
    _approve(shop)
    assert _stock(shop.rice) == D("9.5")


def test_wastage_report(shop):
    today = timezone.localdate()
    for days in range(3):
        day = str(today - timedelta(days=days))
        assert _waste(shop, shop.rice, "1", occurred_on=day, responsible="Anu").status_code == 201
    unpriced = _item(shop, "Herbs", "g", "100", "0")
    _waste(shop, unpriced, "10")
    _approve(shop)
    report = _waste_report(shop)
    assert (D(str(report["total_value"])), report["entries"]) == (D("180.00"), 4)
    assert [row["name"] for row in report["frequent"]] == ["Rice"]
    assert report["missing_cost_items"] == ["Herbs"]
    assert {row["name"]: row["entries"] for row in report["by_person"]} == {"Anu": 3, "Not given": 1}
    assert len(report["by_date"]) == 3
    assert _waste_report(shop, **{"from": str(today), "to": str(today)})["entries"] == 2


@pytest.mark.parametrize("bad", [{"occurred_on": "2999-01-01"}, {"occurred_on": "soon"}, {"unit_code": "pcs"}, {"quantity": "NaN"}, {"quantity": "11"}])
def test_bad_wastage_is_refused(shop, bad):
    assert _waste(shop, shop.rice, bad.pop("quantity", "1"), **bad).status_code == 400
    assert _stock(shop.rice) == 10


# --- housekeeping ----------------------------------------------------------------------------------


def test_removed_item_keeps_its_history_and_frees_its_name(shop):
    url = f"/api/v1/inventory/items/{shop.water.id}/"
    assert shop.api.delete(url).status_code == 400, "stock is not zero"
    shop.api.post(url + "adjust/", {"quantity": "-24"}, format="json")
    assert shop.api.delete(url).status_code == 400, "a dish uses it"
    shop.bottle.delete()
    assert shop.api.delete(url).status_code == 204
    assert InventoryLedger.objects.filter(item=shop.water).count() == 2
    _item(shop, "Water bottle", "pcs", "5", "10")


def test_migration_explains_stock_without_changing_it(shop):
    migration = import_module("apps.inventory.migrations.0006_backfill_dates_and_opening_stock")
    InventoryItem.objects.filter(pk=shop.rice.pk).update(quantity=13)
    for _ in range(2):
        migration.fill(django_apps, None)
    assert _stock(shop.rice) == 13
    assert InventoryLedger.objects.filter(item=shop.rice, note=migration.NOTE).count() == 1


def test_old_orders_never_take_stock(shop):
    order = _order(shop, (shop.bottle, 1))
    import_module("apps.orders.migrations.0003_leave_old_orders_alone").mark_old_lines(django_apps, None)
    collect_payment(order, "Cash")
    assert _stock(shop.water) == 24
    assert OrderItem.objects.get().stock_status == "not_tracked"


def test_dish_profit_uses_the_cost_at_the_time_of_sale(shop):
    combo = MenuItem.objects.get(pk=_combo(shop).data["id"])
    order = create_order(
        restaurant=shop.restaurant,
        user=shop.owner,
        data={
            "order_type": "takeaway",
            "discount": "20",
            "packaging_fee": "15",
            "items": [{"menu_item": str(combo.id), "quantity": 1}, {"menu_item": str(shop.tea.id), "quantity": 6}],
        },
    )
    send_kot(order)
    InventoryItem.objects.update(cost=999)
    cancelled = _order(shop, (combo, 5))
    shop.api.post(f"/api/v1/orders/{cancelled.id}/cancel/")
    rows = {r["name"]: r for r in shop.api.get("/api/v1/reports/dish-profit/").data["rows"]}
    lunch, tea = rows["Lunch combo"], rows["Tea"]
    # ₹110 of a ₹200 bill, less its share of the ₹20 discount. Cost ₹38 as on the day.
    assert (lunch["sales"], lunch["food_cost"], lunch["profit"], lunch["sold"]) == (D("99.00"), D("38.00"), D("61.00"), 1)
    assert (tea["sales"], tea["profit"], tea["sales_without_cost"]) == (D("81.00"), None, 1)
    assert len(shop.api.get("/api/v1/reports/dish-profit/", {"combos": "1"}).data["rows"]) == 1


# --- audit: things that must never happen ---------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_editing_an_item_during_a_sale_keeps_the_sale():
    """The edit reads 10 kg, a sale takes 0.4 kg, then the edit saves. The stock must stay 9.6 kg."""
    shop = _shop()
    order = _order(shop, (shop.meal, 2))
    from apps.inventory.views import InventoryItemSerializer

    reading, sold = Event(), Event()
    original = InventoryItemSerializer.validate_name

    def slow(self, value):
        reading.set()
        sold.wait(1)  # with the row held, the sale cannot finish until this edit is done
        return original(self, value)

    def sell():
        try:
            reading.wait(5)
            send_kot(Order.objects.get(pk=order.pk), shop.owner)
            sold.set()
        finally:
            connection.close()

    with patch.object(InventoryItemSerializer, "validate_name", slow), ThreadPoolExecutor(1) as pool:
        sale = pool.submit(sell)
        res = shop.api.patch(f"/api/v1/inventory/items/{shop.rice.id}/", {"name": "Matta rice"}, format="json")
        sale.result()
    assert res.status_code == 200
    shop.rice.refresh_from_db()
    assert (shop.rice.name, _stock(shop.rice)) == ("Matta rice", D("9.6"))


def _ready_recipe(shop):
    recipe = Recipe.objects.create(restaurant=shop.restaurant, name="Rice pot", yield_qty=10, yield_unit="Plates", prep_type="Pre-prepared")
    recipe.ingredients.create(inventory_item=shop.rice, quantity=2, unit_code="kg")
    batch = ProductionBatch.objects.create(restaurant=shop.restaurant, recipe=recipe, product_name="Rice pot", planned_qty=10)
    return recipe, batch, f"/api/v1/production/batches/{batch.id}/"


@pytest.mark.parametrize("made", ["0", "-3", "abc", "NaN"])
def test_a_batch_needs_a_real_amount(shop, made):
    """0 used to be read as "nothing typed", which stocked the whole planned amount."""
    _, batch, url = _ready_recipe(shop)
    assert shop.api.post(f"{url}complete/", {"actual_qty": made}, format="json").status_code == 400
    batch.refresh_from_db()
    assert (batch.posted, _stock(shop.rice)) == (False, D("10"))


def test_a_batch_planned_before_its_recipe_changed_is_not_posted(shop):
    recipe, _, url = _ready_recipe(shop)
    Recipe.objects.filter(pk=recipe.pk).update(prep_type="Made to Order")
    assert shop.api.post(f"{url}complete/", {"actual_qty": 10}, format="json").status_code == 400
    assert _stock(shop.rice) == D("10")


def test_leftovers_written_off_match_the_stock(shop):
    recipe, batch, url = _ready_recipe(shop)
    assert shop.api.post(f"{url}complete/", {"actual_qty": 10}, format="json").status_code == 200
    assert shop.api.post(f"{url}balance-waste/", {"quantity": "12"}, format="json").status_code == 400
    assert shop.api.post(f"{url}balance-waste/", {"quantity": "4"}, format="json").status_code == 200
    _approve(shop)
    batch.refresh_from_db()
    recipe.refresh_from_db()
    assert (batch.wastage_qty, _stock(recipe.output_item)) == (D("4"), D("6"))


def test_cooking_without_a_ticket_still_takes_stock(shop):
    order = _order(shop, (shop.meal, 1))
    url = f"/api/v1/orders/{order.id}/"
    shop.api.post(f"{url}transition/", {"status": "preparing"}, format="json")
    assert _stock(shop.rice) == D("9.8")
    for status in ("ready", "completed"):
        shop.api.post(f"{url}transition/", {"status": status}, format="json")
    assert _stock(shop.rice) == D("9.8")


def test_a_cancelled_bottle_goes_back_but_cooked_food_does_not(shop):
    order = _order(shop, (shop.meal, 1), (shop.bottle, 2))
    ticket = send_kot(order, shop.owner)
    shop.api.patch(f"/api/v1/kitchen/{ticket.id}/", {"stage": "preparing"}, format="json")
    assert (_stock(shop.rice), _stock(shop.water)) == (D("9.8"), D("22"))
    shop.api.post(f"/api/v1/orders/{order.id}/cancel/")
    assert (_stock(shop.rice), _stock(shop.water)) == (D("9.8"), D("24"))
    served = _order(shop, (shop.bottle, 2))
    send_kot(served, shop.owner)
    shop.api.post(f"/api/v1/orders/{served.id}/transition/", {"status": "served"}, format="json")
    shop.api.post(f"/api/v1/orders/{served.id}/cancel/")
    assert _stock(shop.water) == D("22")


def test_refund_does_not_move_stock(shop):
    order = _order(shop, (shop.meal, 1))
    send_kot(order, shop.owner)
    collect_payment(order, "Cash", shop.owner)
    before = InventoryLedger.objects.count()
    res = shop.api.post(f"/api/v1/orders/{order.id}/refund/", {"method": "Cash", "reason": "Cold food"}, format="json")
    assert (res.status_code, InventoryLedger.objects.count(), _stock(shop.rice)) == (200, before, D("9.8"))


def test_a_pack_in_use_stays(shop):
    url = f"/api/v1/inventory/items/{shop.rice.id}/"
    shop.api.patch(url, {"packs": [{"code": "bag", "factor": "25"}]}, format="json")
    line = shop.recipe.ingredients.get(inventory_item=shop.rice)
    line.unit_code, line.quantity, line.wastage_qty = "Bag", D("0.04"), 0
    line.save()
    assert shop.api.patch(url, {"packs": []}, format="json").status_code == 400
    assert shop.api.patch(url, {"packs": [{"code": "bag", "factor": "50"}]}, format="json").status_code == 200


def test_an_item_on_an_open_purchase_stays(shop):
    salt = _item(shop, "Salt", "kg", "0", "20")
    supplier = Supplier.objects.create(restaurant=shop.restaurant, name="Nila")
    body = {"supplier": str(supplier.id), "lines": [{"item": str(salt.id), "quantity": "2", "unit_cost": "20"}]}
    po = shop.api.post("/api/v1/inventory/purchases/", body, format="json").data
    assert shop.api.delete(f"/api/v1/inventory/items/{salt.id}/").status_code == 400
    assert shop.api.delete(f"/api/v1/inventory/purchases/{po['id']}/").status_code == 204
    assert shop.api.delete(f"/api/v1/inventory/items/{salt.id}/").status_code == 204


def test_purchase_numbers_do_not_repeat(shop):
    supplier = Supplier.objects.create(restaurant=shop.restaurant, name="Nila")
    body = {"supplier": str(supplier.id), "lines": [{"item": str(shop.rice.id), "quantity": "1", "unit_cost": "20"}]}
    made = [shop.api.post("/api/v1/inventory/purchases/", body, format="json").data for _ in range(2)]
    shop.api.delete(f"/api/v1/inventory/purchases/{made[0]['id']}/")
    assert shop.api.post("/api/v1/inventory/purchases/", body, format="json").data["number"] == "PO-0003"


def test_tiny_changes_leave_no_empty_records(shop):
    before = InventoryLedger.objects.count()
    for path, body in (("adjust", {}), ("waste", {"waste_kind": "loss", "waste_reason": "spoiled"})):
        res = shop.api.post(f"/api/v1/inventory/items/{shop.rice.id}/{path}/", {"quantity": "0.00001", **body}, format="json")
        assert res.status_code == 400
    assert InventoryLedger.objects.count() == before
