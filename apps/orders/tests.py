"""Order, payment and kitchen rules that protect the till and the kitchen."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.billing.services import provision_restaurant
from apps.customers.models import RestaurantCustomer
from apps.menu.models import MenuItem
from apps.notifications.models import Notification
from apps.orders.models import DiningTable, KitchenTicket, Order
from apps.orders.services import create_order

User = get_user_model()
pytestmark = pytest.mark.django_db


@pytest.fixture
def shop():
    owner = User.objects.create_user(
        email="till@test.com", password="demo1234", user_kind="staff", display_name="Till"
    )
    restaurant = provision_restaurant(owner=owner, name="Till House")
    item = MenuItem.objects.create(restaurant=restaurant, name="Biriyani", price=Decimal("200"))
    staff = APIClient()
    staff.credentials(
        HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(owner)}", HTTP_X_RESTAURANT_ID=str(restaurant.id)
    )
    guest = User.objects.create_user(
        email="guest@test.com", password="demo1234", user_kind="customer", display_name="Guest"
    )
    customer = APIClient()
    customer.force_authenticate(guest)
    return SimpleNamespace(
        restaurant=restaurant,
        owner=owner,
        item=item,
        staff=staff,
        customer=customer,
        store=f"/api/v1/storefront/{restaurant.slug}",
    )


def _line(shop, **extra):
    return {"menu_item": str(shop.item.id), "name": "x", "quantity": 1, "unit_price": "1", **extra}


def _order(shop, **extra):
    body = {"order_type": "dine_in", "items": [_line(shop)], **extra}
    res = shop.staff.post("/api/v1/orders/", body, format="json")
    assert res.status_code == 201, res.data
    return res.data


def _act(shop, order, action, body=None):
    return shop.staff.post(f"/api/v1/orders/{order['id']}/{action}/", body or {}, format="json")


def _checkout(shop, **extra):
    body = {"order_type": "takeaway", "items": [_line(shop)], **extra}
    return shop.customer.post(f"{shop.store}/checkout/", body, format="json")


# --- money -----------------------------------------------------------------


def test_customer_cannot_set_own_discount_or_fees(shop):
    res = _checkout(shop, discount="199", packaging_fee="0")
    assert res.status_code == 201
    assert Decimal(res.data["discount"]) == 0
    assert Decimal(res.data["packaging_fee"]) == 15
    assert Decimal(res.data["total"]) == Decimal("225.00")  # 200 + 5% GST + 15 packaging


def test_delivery_fee_and_minimum_are_enforced(shop):
    low = _checkout(shop, order_type="delivery")
    assert low.status_code == 400
    assert "Minimum order" in str(low.data)
    assert Order.objects.count() == 0

    ok = _checkout(shop, order_type="delivery", items=[_line(shop, quantity=2)])
    assert ok.status_code == 201
    assert Decimal(ok.data["total"]) == Decimal("475.00")  # 400 + 20 GST + 40 delivery + 15 packaging


@pytest.mark.parametrize("quantity", [0, -1, "NaN"])
def test_bad_quantity_is_rejected(shop, quantity):
    res = _checkout(shop, items=[_line(shop, quantity=2), _line(shop, quantity=quantity)])
    assert res.status_code == 400
    assert Order.objects.count() == 0


def test_empty_order_is_rejected(shop):
    assert _checkout(shop, items=[]).status_code == 400
    assert KitchenTicket.objects.count() == 0


def test_service_rejects_negative_fee_for_callers_that_skip_the_serializer(shop):
    with pytest.raises(ValidationError):
        create_order(
            restaurant=shop.restaurant,
            user=None,
            data={"order_type": "takeaway", "items": [_line(shop)], "delivery_fee": "-50"},
        )


def test_order_can_only_be_paid_once(shop):
    order = _order(shop)
    assert _act(shop, order, "collect_payment", {"payment_mode": "Cash"}).status_code == 200
    again = _act(shop, order, "collect_payment", {"payment_mode": "UPI"})
    assert again.status_code == 400
    assert Order.objects.get(pk=order["id"]).payment_mode == "Cash"


def test_order_numbers_do_not_repeat_after_delete(shop):
    first, second = _order(shop), _order(shop)
    Order.objects.get(pk=first['id']).delete()
    assert _order(shop)["number"] != second["number"]


@pytest.mark.django_db(transaction=True)
def test_simultaneous_orders_get_different_numbers(shop):
    def place(_):
        try:
            return create_order(
                restaurant=shop.restaurant,
                user=shop.owner,
                data={"order_type": "takeaway", "items": [_line(shop)]},
            ).number
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        numbers = list(pool.map(place, range(12)))
    assert len(set(numbers)) == 12


# --- kitchen ---------------------------------------------------------------


def test_sending_kot_again_does_not_duplicate_ticket(shop):
    order = _order(shop)
    first, second = _act(shop, order, "send_kot"), _act(shop, order, "send_kot")
    assert first.data["id"] == second.data["id"]
    assert KitchenTicket.objects.count() == 1


def test_ticket_shows_table_and_cooking_note(shop):
    table = DiningTable.objects.create(restaurant=shop.restaurant, code="T9")
    order = _order(shop, table=str(table.id), items=[_line(shop, notes="No peanuts")])
    ticket = _act(shop, order, "send_kot").data
    assert ticket["table_code"] == "T9"
    assert ticket["lines"][0]["instructions"] == "No peanuts"


def test_cancelled_order_leaves_kitchen_and_stays_cancelled(shop):
    order = _order(shop)
    ticket = _act(shop, order, "send_kot").data
    assert len(shop.staff.get("/api/v1/kitchen/").data) == 1
    assert _act(shop, order, "cancel").status_code == 200

    assert shop.staff.get("/api/v1/kitchen/").data == []
    assert _act(shop, order, "collect_payment").status_code == 400
    assert _act(shop, order, "send_kot").status_code == 400
    assert _act(shop, order, "transition", {"status": "preparing"}).status_code == 400
    patch = shop.staff.patch(f"/api/v1/kitchen/{ticket['id']}/", {"stage": "preparing"}, format="json")
    assert patch.status_code == 400
    assert Order.objects.get(pk=order["id"]).status == "cancelled"


def test_kitchen_never_moves_a_paid_order_backwards(shop):
    order = _order(shop)
    ticket = _act(shop, order, "send_kot").data
    assert _act(shop, order, "collect_payment").data["status"] == "completed"
    for stage in ("preparing", "ready", "completed"):
        res = shop.staff.patch(f"/api/v1/kitchen/{ticket['id']}/", {"stage": stage}, format="json")
        assert res.data["stage"] == stage
        assert Order.objects.get(pk=order["id"]).status == "completed"


def test_invalid_kitchen_stage_is_rejected(shop):
    ticket = _act(shop, _order(shop), "send_kot").data
    res = shop.staff.patch(f"/api/v1/kitchen/{ticket['id']}/", {"stage": "banana"}, format="json")
    assert res.status_code == 400


# --- customer app ----------------------------------------------------------


def test_dine_in_order_carries_the_table(shop):
    DiningTable.objects.create(restaurant=shop.restaurant, code="T5")
    session = shop.customer.post(
        f"{shop.store}/tables/", {"join_code": "unknown", "table_code": "T5"}, format="json"
    )
    assert session.status_code == 200
    res = _checkout(shop, order_type="dine_in", session=session.data["id"])
    assert res.status_code == 201
    assert res.data["table_code"] == "T5"
    assert Decimal(res.data["total"]) == Decimal("210.00")


def test_customer_can_cancel_only_before_the_kitchen_starts(shop):
    first = _checkout(shop).data
    res = shop.customer.post(f"{shop.store}/orders/{first['id']}/cancel/")
    assert res.status_code == 200
    assert res.data["status"] == "cancelled"

    second = _checkout(shop).data
    ticket = KitchenTicket.objects.get(order_id=second["id"])
    shop.staff.patch(f"/api/v1/kitchen/{ticket.id}/", {"stage": "preparing"}, format="json")
    assert shop.customer.post(f"{shop.store}/orders/{second['id']}/cancel/").status_code == 400
    assert Order.objects.get(pk=second["id"]).status == "preparing"


def test_customer_cannot_cancel_someone_elses_order(shop):
    order = _order(shop)
    assert shop.customer.post(f"{shop.store}/orders/{order['id']}/cancel/").status_code == 404


def test_guest_asks_for_the_bill_once_and_the_visit_ends_when_the_table_is_freed(shop):
    table = DiningTable.objects.create(restaurant=shop.restaurant, code="T6")

    def open_table():
        return shop.customer.post(f"{shop.store}/tables/", {"table_code": "T6"}, format="json").data["id"]

    visit = open_table()
    bill = f"{shop.store}/tables/{visit}/bill/"
    assert shop.customer.post(bill).status_code == 400  # nothing ordered yet
    _checkout(shop, order_type="dine_in", session=visit)
    assert shop.customer.post(bill).status_code == 200
    assert shop.customer.post(bill).status_code == 200
    asked = Notification.objects.filter(restaurant=shop.restaurant, kind="bill_requested")
    assert asked.count() == 1
    assert open_table() == visit

    _checkout(shop, order_type="dine_in", session=visit)  # one more round, then the bill again
    shop.customer.post(bill)
    assert asked.count() == 2

    res = shop.staff.patch(f"/api/v1/tables/{table.pk}/", {"status": "free"}, format="json")
    assert res.status_code == 200
    assert shop.customer.post(bill).status_code == 400
    assert open_table() != visit


def _register(shop, **extra):
    body = {"name": "Nisha", "phone": "98470 11223", "email": "nisha@test.com", "password": "Tr0ub4dor-9", **extra}
    return APIClient().post(f"{shop.store}/register/", body, format="json")


def test_new_guest_registers_and_orders(shop):
    res = _register(shop)
    assert res.status_code == 201, res.data
    guest = APIClient()
    guest.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}")
    body = {"order_type": "takeaway", "items": [_line(shop)]}
    order = guest.post(f"{shop.store}/checkout/", body, format="json")
    assert order.status_code == 201
    assert order.data["customer_name"] == "Nisha"
    assert RestaurantCustomer.objects.get(restaurant=shop.restaurant).phone == "9847011223"
    assert guest.get("/api/v1/orders/", HTTP_X_RESTAURANT_ID=str(shop.restaurant.id)).status_code == 403
    assert "email" in _register(shop, phone="9847011224").data
    assert "phone" in _register(shop, email="other@test.com").data


def test_a_typed_phone_number_does_not_hand_over_someones_points(shop):
    saved = RestaurantCustomer.objects.create(
        restaurant=shop.restaurant, name="Nisha", phone="+919847011223", points_balance=300
    )
    assert _register(shop).status_code == 400
    assert not User.objects.filter(email="nisha@test.com").exists()

    saved.email = "Nisha@test.com"
    saved.save()
    assert _register(shop).status_code == 201
    saved.refresh_from_db()
    assert saved.user.email == "nisha@test.com"
    assert saved.points_balance == 300
