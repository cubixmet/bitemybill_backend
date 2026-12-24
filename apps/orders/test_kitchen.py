"""Marking dishes ready one by one, and the order that follows them."""

from decimal import Decimal as D

import pytest
from django.contrib.auth import get_user_model

from apps.audit.models import AuditLog
from apps.inventory.test_stock_flow import _client, _order, _shop, _stock
from apps.menu.models import MenuItem
from apps.orders.editing import edit_bill
from apps.orders.models import KitchenTicket, Order
from apps.orders.services import Priced, add_line, advance_ticket, cancel_order, compute_totals, send_kot
from apps.restaurants.models import RestaurantMembership, Role

pytestmark = pytest.mark.django_db


@pytest.fixture
def shop():
    s = _shop()
    user = get_user_model().objects.create_user(email="cook@t.com", password="demo1234", user_kind="staff")
    RestaurantMembership.objects.create(user=user, restaurant=s.restaurant, role=Role.objects.get(code="kitchen"))
    s.cook = _client(user, s.restaurant)
    return s


def _mark(s, ticket, name, ready=True):
    line = ticket.lines.get(name__startswith=name)
    return s.cook.patch(f"/api/v1/kitchen/{ticket.pk}/items/{line.pk}/", {"ready": ready}, format="json")


def _state(order, ticket):
    order.refresh_from_db()
    ticket.refresh_from_db()
    return order.status, ticket.stage, {line.name: line.stage for line in ticket.lines.all()}


def test_each_dish_is_marked_alone_and_the_last_one_finishes_the_order(shop):
    order = _order(shop, (shop.meal, 2), (shop.tea, 1))
    ticket = send_kot(order, shop.owner)
    assert _mark(shop, ticket, "Tea").status_code == 200
    assert _state(order, ticket) == ("preparing", "preparing", {"Meals": "queued", "Tea": "ready"})
    assert {i.name: i.kitchen_status for i in order.items.all()} == {"Meals": "queued", "Tea": "ready"}
    assert _mark(shop, ticket, "Tea").status_code == 200  # a double tap changes nothing
    res = _mark(shop, ticket, "Meals")
    assert (res.data["stage"], {row["stage"] for row in res.data["lines"]}) == ("ready", {"ready"})
    assert _state(order, ticket)[:2] == ("ready", "ready")
    # A mistake is taken back.
    _mark(shop, ticket, "Meals", ready=False)
    assert _state(order, ticket) == ("preparing", "preparing", {"Meals": "queued", "Tea": "ready"})
    assert AuditLog.objects.filter(action="kitchen.dish_ready").count() == 3
    assert _stock(shop.rice) == D("9.6"), "marking dishes never moves stock"


def test_order_waits_for_every_ticket(shop):
    order = _order(shop, (shop.meal, 1))
    first = send_kot(order, shop.owner)
    _mark(shop, first, "Meals")
    assert _state(order, first)[0] == "ready"
    add_line(order, Priced(shop.tea, shop.tea.price), {}, D("1"))
    compute_totals(order)
    second = send_kot(order, shop.owner)
    assert _state(order, second)[0] == "preparing", "another dish was ordered"
    advance_ticket(first, KitchenTicket.Stage.COMPLETED)
    assert _state(order, second)[0] == "preparing", "one ticket is still cooking"
    _mark(shop, second, "Tea")
    assert _state(order, second)[0] == "ready"


def test_whole_ticket_button_marks_every_dish(shop):
    order = _order(shop, (shop.meal, 1), (shop.tea, 1))
    ticket = send_kot(order, shop.owner)
    shop.cook.patch(f"/api/v1/kitchen/{ticket.pk}/", {"stage": "ready"}, format="json")
    assert _state(order, ticket) == ("ready", "ready", {"Meals": "ready", "Tea": "ready"})


def test_tickets_from_before_this_feature(shop):
    order = _order(shop, (shop.meal, 1), (shop.tea, 1))
    ticket = send_kot(order, shop.owner)
    KitchenTicket.objects.filter(pk=ticket.pk).update(stage="ready")
    Order.objects.filter(pk=order.pk).update(status="ready")
    assert _mark(shop, ticket, "Tea", ready=False).status_code == 200
    assert _state(order, ticket)[2] == {"Meals": "ready", "Tea": "queued"}


def test_combo_parts_are_marked_alone(shop):
    combo = MenuItem.objects.create(restaurant=shop.restaurant, name="Lunch", price=110, is_combo=True)
    combo.components.create(item=shop.meal, quantity=1)
    combo.components.create(item=shop.tea, quantity=1)
    order = _order(shop, (combo, 1))
    ticket = send_kot(order, shop.owner)
    _mark(shop, ticket, "Meals")
    assert order.items.get().kitchen_status == "queued"
    _mark(shop, ticket, "Tea")
    assert order.items.get().kitchen_status == "ready"


def test_taking_off_the_last_dish_cooking_makes_the_rest_ready(shop):
    order = _order(shop, (shop.meal, 1), (shop.tea, 1))
    ticket = send_kot(order, shop.owner)
    _mark(shop, ticket, "Tea")
    tea = order.items.get(menu_item=shop.tea)
    edit_bill(order, {"reason": "Changed mind", "items": [{"id": tea.pk, "quantity": "1"}]}, shop.owner)
    assert _state(order, ticket) == ("ready", "ready", {"Tea": "ready"})


def test_marks_are_refused_when_they_make_no_sense(shop):
    order = _order(shop, (shop.meal, 1), (shop.tea, 1))
    ticket = send_kot(order, shop.owner)
    line = ticket.lines.first()
    url = f"/api/v1/kitchen/{ticket.pk}/items/{line.pk}/"
    assert shop.cook.patch(url, {"ready": "maybe"}, format="json").status_code == 400
    assert shop.cook.patch(url.replace(str(line.pk), str(order.pk)), {"ready": True}, format="json").status_code == 400
    assert _shop("Other").api.patch(url, {"ready": True}, format="json").status_code == 404
    user = get_user_model().objects.create_user(email="w@t.com", password="demo1234", user_kind="staff")
    role = Role.objects.create(code="looker", name="Looker")
    RestaurantMembership.objects.create(user=user, restaurant=shop.restaurant, role=role)
    assert _client(user, shop.restaurant).patch(url, {"ready": True}, format="json").status_code == 403
    advance_ticket(ticket, "completed")
    assert shop.cook.patch(url, {"ready": False}, format="json").status_code == 400
    cancel_order(order, user=shop.owner)
    assert "cancelled" in str(shop.cook.patch(url, {"ready": True}, format="json").data)


def test_a_paid_order_stays_completed(shop):
    order = _order(shop, (shop.meal, 1))
    ticket = send_kot(order, shop.owner)
    Order.objects.filter(pk=order.pk).update(status="completed")
    _mark(shop, ticket, "Meals")
    assert _state(order, ticket)[:2] == ("completed", "ready")
