"""Combos, discounts in rupees, credit at the till, changed bills, the activity log and clocking in."""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.accounting.test_money_flow import API, _assert_agree, _client, _net, _shop
from apps.accounting.test_people_and_bills import _as, _get, _post
from apps.audit.models import AuditLog
from apps.customers.models import RestaurantCustomer
from apps.inventory.models import InventoryLedger
from apps.menu.models import MenuItem
from apps.orders.models import KitchenTicketItem, Order, OrderEdit, OrderItem
from apps.orders.tax import share_discount
from apps.staff.models import Attendance, ClockPunch, DailyWageSettlement, StaffProfile

pytestmark = pytest.mark.django_db
PLACE = {"latitude": "10.000000", "longitude": "76.000000"}
FAR = {"latitude": "10.100000", "longitude": "76.000000"}


@pytest.fixture
def shop(settings, tmp_path):
    settings.PRIVATE_MEDIA_ROOT = tmp_path
    s = _shop("Counter One")
    conf = s.restaurant.settings
    conf.tax_enabled = False
    conf.save()
    s.tea = MenuItem.objects.create(restaurant=s.restaurant, name="Tea", price=10)
    s.porotta = MenuItem.objects.create(restaurant=s.restaurant, name="Porotta", price=50)
    return s


def _sell(s, *lines, api=None, **extra):
    items = [{"menu_item": str(dish.pk), "name": "x", "unit_price": "0", "quantity": n} for dish, n in lines]
    return _post(s, "/orders/", {"order_type": "takeaway", "items": items, **extra}, api=api)


def _last(action):
    return AuditLog.objects.filter(action=action).order_by("-created_at").first()


# --- discounts -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "amounts,discount,shares",
    [
        ((10, 50), 6, ("1.00", "5.00")),
        ((10, 10, 10), 10, ("3.33", "3.34", "3.33")),
        ((10, 50), 100, ("10.00", "50.00")),
        ((10, 50), 0, ("0", "0")),
        ((0, 0), 5, ("0", "0")),
    ],
)
def test_a_discount_is_shared_by_price(amounts, discount, shares):
    got = share_discount([D(a) for a in amounts], D(discount))
    assert got == [D(share) for share in shares]


def test_each_dish_keeps_its_part_but_the_bill_does_not_show_it(shop):
    order = _sell(shop, (shop.tea, 1), (shop.porotta, 1), discount="6")
    assert order["total"] == "54.00"
    assert {i["name"]: i["discount"] for i in order["items"]} == {"Tea": "1.00", "Porotta": "5.00"}
    rows = {r["name"]: r for r in _get(shop, "/reports/dish-profit/")["rows"]}
    assert rows["Tea"]["discount"] == 1 and rows["Porotta"]["discount"] == 5
    assert rows["Porotta"]["sales"] == 45
    from apps.printing.documents import bill

    printed = str(bill(Order.objects.get(pk=order["id"])))
    assert "6.00" in printed and "'5.00'" not in printed and "'1.00'" not in printed


def test_discount_at_payment_and_its_limit(shop):
    order = _sell(shop, (shop.tea, 1), (shop.porotta, 1))
    path = f"/orders/{order['id']}/collect_payment/"
    _post(shop, path, {"payment_mode": "Cash", "discount": "61"}, expect=400)
    paid = _post(shop, path, {"payments": [{"method": "Cash", "amount": "54"}], "discount": "6"})
    assert (paid["discount"], paid["payment_status"], paid["balance"]) == ("6.00", "paid", "0.00")
    assert _last("order.discounted").payload["discount"] == ["0", "6"]
    _post(shop, "/orders/", {"order_type": "takeaway", "discount": "11", "items": [{"menu_item": str(shop.tea.pk), "name": "x", "unit_price": "1"}]}, expect=400)
    _assert_agree(shop)


def test_old_bills_get_their_shares(shop):
    order = _sell(shop, (shop.tea, 1), (shop.porotta, 1), discount="6")
    OrderItem.objects.update(discount=0)
    call_command("share_old_discounts")
    assert sorted(OrderItem.objects.filter(order=order["id"]).values_list("discount", flat=True)) == [1, 5]


# --- combos --------------------------------------------------------------------------------------


def _combo(s, expect=None, **extra):
    parts = [{"item": str(s.tea.pk), "quantity": "2"}, {"item": str(s.porotta.pk), "quantity": "1"}]
    return _post(s, "/menu/items/", {"name": "Tea time", "is_combo": True, "components": parts, **extra}, expect=expect)


def test_combo_offer_sets_the_price_and_follows_its_dishes(shop):
    combo = _combo(shop, combo_offer="amount", combo_off="15")
    assert (combo["price"], combo["separate_price"], combo["saving"]) == ("55.00", D("70.00"), D("15.00"))
    assert combo["category_name"] == "Combos"
    res = shop.api.patch(f"{API}/menu/items/{shop.porotta.pk}/", {"price": "60"}, format="json")
    assert res.status_code == 200
    assert MenuItem.objects.get(pk=combo["id"]).price == 65
    half = _combo(shop, combo_offer="percent", combo_off="50")
    assert half["price"] == "40.00"
    own = _combo(shop, price="66")
    assert own["price"] == "66.00" and own["saving"] == 14
    assert MenuItem.objects.filter(restaurant=shop.restaurant, category__name="Combos").count() == 3


def test_combo_offer_rules(shop):
    _combo(shop, combo_offer="amount", combo_off="71", expect=400)
    _combo(shop, combo_offer="percent", combo_off="101", expect=400)
    _combo(shop, expect=400)  # its own price is missing
    _combo(shop, price="5", offer_from="2026-02-02", offer_until="2026-02-01", expect=400)
    _post(shop, "/menu/items/", {"name": "No price"}, expect=400)


def test_combo_is_sold_only_on_its_days(shop):
    today = timezone.localdate()
    combo = _combo(shop, price="60", offer_from=str(today), offer_until=str(today))
    dish = MenuItem.objects.get(pk=combo["id"])
    order = _sell(shop, (dish, 1))
    assert [c["name"] for c in order["items"][0]["components"]] == ["Tea", "Porotta"]
    MenuItem.objects.filter(pk=dish.pk).update(offer_until=today - timedelta(days=1), offer_from=None)
    items = [{"menu_item": str(dish.pk), "name": "x", "unit_price": "0"}]
    _post(shop, "/orders/", {"order_type": "takeaway", "items": items}, expect=400)
    menu = shop.api.get(f"{API}/storefront/{shop.restaurant.slug}/menu/").data["items"]
    assert "Tea time" not in [i["name"] for i in menu]


# --- credit --------------------------------------------------------------------------------------


def test_cashier_gives_credit_to_a_new_person_by_phone(shop):
    cashier = _as(shop, "cashier")
    order = _sell(shop, (shop.porotta, 2), api=cashier)
    path = f"/orders/{order['id']}/collect_payment/"
    body = {"on_credit": True, "payments": [{"method": "UPI", "amount": "30"}]}
    _post(shop, path, {**body, "customer_name": "Beena"}, expect=400, api=cashier)
    _post(shop, path, {**body, "customer_phone": "9847000001"}, expect=400, api=cashier)
    done = _post(shop, path, {**body, "customer_name": "Beena", "customer_phone": "+91 98470 00001"}, api=cashier)
    assert (done["on_credit"], done["amount_paid"], done["balance"], done["customer_phone"]) == (True, "30.00", "70.00", "9847000001")
    beena = RestaurantCustomer.objects.get(phone="9847000001")
    assert beena.credit_enabled
    entry = _last("order.credit")
    assert entry.label == order["number"] and entry.payload["on_credit"] == "70" and entry.payload["customer"] == "Beena"
    # The same number again is the same person, also with nothing paid.
    second = _sell(shop, (shop.tea, 1), api=cashier)
    _post(shop, f"/orders/{second['id']}/collect_payment/", {"on_credit": True, "customer_phone": "9847000001"}, api=cashier)
    assert RestaurantCustomer.objects.filter(restaurant=shop.restaurant).count() == 1
    assert _get(shop, f"/customers/{beena.pk}/")["outstanding"] == "80.00"
    # More money for a bill already on credit counts, and a bill paid in full still carries the name.
    again = _post(shop, path, {"on_credit": True, "customer_phone": "9847000001", "payments": [{"method": "Cash", "amount": "20"}]}, api=cashier)
    assert again["balance"] == "50.00"
    third = _sell(shop, (shop.tea, 1), api=cashier)
    whole = {"on_credit": True, "customer_phone": "9847000001", "payments": [{"method": "Cash", "amount": "10"}]}
    full = _post(shop, f"/orders/{third['id']}/collect_payment/", whole, api=cashier)
    assert (full["payment_status"], full["on_credit"], full["customer_name"]) == ("paid", False, "Beena")
    _assert_agree(shop)


def test_a_manager_can_stop_credit_for_someone(shop):
    cashier = _as(shop, "cashier")
    person = RestaurantCustomer.objects.create(restaurant=shop.restaurant, name="Anil", phone="9847000002", credit_enabled=True)
    assert shop.api.patch(f"{API}/customers/{person.pk}/", {"credit_enabled": False}, format="json").data["credit_blocked"]
    order = _sell(shop, (shop.tea, 1), api=cashier)
    path = f"/orders/{order['id']}/collect_payment/"
    said = _post(shop, path, {"on_credit": True, "customer_phone": "9847000002"}, expect=400, api=cashier)
    assert "switched off credit" in str(said)
    waiter = _as(shop, "waiter")
    said = _post(shop, path, {"on_credit": True, "customer_phone": "9847000003", "customer_name": "New"}, expect=400, api=waiter)
    assert "not switched on" in str(said)
    assert not RestaurantCustomer.objects.filter(phone="9847000003").exists()


# --- changing a bill -----------------------------------------------------------------------------


def _edit(s, order, expect=None, api=None, **body):
    return _post(s, f"/orders/{order['id']}/edit-bill/", {"reason": "Typed wrong", **body}, expect=expect, api=api)


def _rows(order, **change):
    return [{"id": i["id"], "quantity": change.get(i["name"], i["quantity"])} for i in order["items"] if change.get(i["name"]) != 0]


def test_only_some_roles_change_a_bill_and_a_reason_is_needed(shop):
    order = _sell(shop, (shop.tea, 2))
    for role, code in (("cashier", 403), ("waiter", 403), ("accountant", 403)):
        _edit(shop, order, items=_rows(order, Tea="1"), expect=code, api=_as(shop, role))
    _post(shop, f"/orders/{order['id']}/edit-bill/", {"items": _rows(order, Tea="1")}, expect=400)
    _edit(shop, order, items=_rows(order, Tea="1"), reason="  ", expect=400)
    assert not OrderEdit.objects.exists()
    _edit(shop, order, items=_rows(order, Tea="1"), api=_as(shop, "manager"))
    assert OrderEdit.objects.get().reason == "Typed wrong"


def test_an_edit_is_recorded_and_everything_follows_it(shop):
    order = _sell(shop, (shop.tea, 2), (shop.porotta, 1), discount="7")
    _post(shop, f"/orders/{order['id']}/send_kot/")
    _post(shop, f"/orders/{order['id']}/collect_payment/", {"payment_mode": "Cash"})
    new = [*_rows(order, Tea="1"), {"menu_item": str(shop.porotta.pk), "quantity": "1"}]
    done = _edit(shop, order, items=new, discount="11", was_total=order["total"])
    assert (done["subtotal"], done["total"], done["balance"], done["payment_status"]) == ("110.00", "99.00", "36.00", "partial")
    assert sum(D(i["discount"]) for i in done["items"]) == 11
    edit = done["edits"][0]
    assert edit["changes"] == ["Tea: 2 → 1", "Porotta × 1 added", "Discount: ₹7 → ₹11"]
    assert (edit["total_before"], edit["total_after"], edit["before"]["total"]) == ("63.00", "99.00", "63.00")
    entry = _last("order.edited")
    assert entry.payload["reason"] == "Typed wrong" and entry.payload["total"] == ["63", "99"] and entry.actor
    # The kitchen has one tea less and only the extra porotta as a new dish.
    dishes = KitchenTicketItem.objects.filter(ticket__order=order["id"]).values_list("name", "quantity")
    assert sorted(dishes) == [("Porotta", 1), ("Porotta", 1), ("Tea", 1)]
    # A screen that still shows the old bill cannot overwrite the new one.
    _edit(shop, order, items=_rows(order), was_total="63.00", expect=400)
    _assert_agree(shop)


def test_money_left_over_goes_back_without_lowering_the_sale_twice(shop):
    order = _sell(shop, (shop.porotta, 2))
    _post(shop, f"/orders/{order['id']}/collect_payment/", {"payment_mode": "Cash"})
    done = _edit(shop, order, items=_rows(order, Porotta="1"))
    assert (done["total"], done["refund_due"], done["payment_status"]) == ("50.00", "50.00", "paid")
    path = f"/orders/{order['id']}/refund/"
    _post(shop, path, {"refunds": [{"method": "Cash", "amount": "60"}], "reason": "x"}, expect=400)
    back = _post(shop, path, {"refunds": [{"method": "Cash", "amount": "50"}]})
    assert (back["returned_amount"], back["refund_due"], back["balance"], back["amount_paid"]) == ("0.00", "0.00", "0.00", "50.00")
    assert -50 in _net(shop).values()
    _assert_agree(shop)


@pytest.mark.parametrize("wasted,left", [(False, -1), (True, -3)])
def test_stock_follows_the_bill(shop, wasted, left):
    from apps.inventory.models import InventoryItem, Unit

    unit, _ = Unit.objects.get_or_create(code="pcs", defaults={"name": "Pieces"})
    leaf = InventoryItem.objects.create(restaurant=shop.restaurant, name="Tea cup", unit=unit, quantity=0, cost=3)
    MenuItem.objects.filter(pk=shop.tea.pk).update(stock_item=leaf)
    order = _sell(shop, (shop.tea, 3), (shop.porotta, 1))
    _post(shop, f"/orders/{order['id']}/send_kot/")
    _edit(shop, order, items=_rows(order, Tea="1"), wasted=wasted)
    leaf.refresh_from_db()
    assert leaf.quantity == left
    line = OrderItem.objects.get(order=order["id"], name="Tea")
    assert (line.quantity, line.food_cost) == (1, 3)
    # The rest comes off too, then the order is cancelled: nothing is put back twice.
    _edit(shop, order, items=_rows(order, Tea=0), wasted=wasted)
    _post(shop, f"/orders/{order['id']}/cancel/")
    leaf.refresh_from_db()
    assert leaf.quantity == (-3 if wasted else 0)
    assert sum(InventoryLedger.objects.filter(item=leaf).values_list("quantity", flat=True)) == leaf.quantity
    _assert_agree(shop)


def test_bills_that_cannot_be_changed(shop):
    order = _sell(shop, (shop.tea, 1))
    _edit(shop, order, items=[], expect=400)
    _edit(shop, order, items=_rows(order), expect=400)  # nothing changed
    _edit(shop, order, discount="11", expect=400)
    _edit(shop, order, items=[{"id": order["id"], "quantity": "1"}], expect=400)
    _post(shop, f"/orders/{order['id']}/cancel/")
    _edit(shop, order, items=_rows(order, Tea="2"), expect=400)
    assert not OrderEdit.objects.exists()


def test_a_bill_on_credit_stays_within_the_limit(shop):
    order = _sell(shop, (shop.porotta, 1))
    _post(shop, f"/orders/{order['id']}/collect_payment/", {"on_credit": True, "customer_name": "Beena", "customer_phone": "9847000001"})
    RestaurantCustomer.objects.update(credit_limit=100)
    _edit(shop, order, items=_rows(order, Porotta="3"), expect=400)
    done = _edit(shop, order, items=_rows(order, Porotta="2"))
    assert done["balance"] == "100.00" and done["on_credit"]
    _assert_agree(shop)


# --- the activity log ----------------------------------------------------------------------------


def test_every_change_is_logged_once_with_what_changed(shop):
    AuditLog.objects.all().delete()
    made = _post(shop, "/menu/items/", {"name": "Kappa", "price": "40"})
    shop.api.patch(f"{API}/menu/items/{made['id']}/", {"price": "45"}, format="json")
    shop.api.patch(f"{API}/menu/items/{made['id']}/", {"price": "45"}, format="json")
    shop.api.delete(f"{API}/menu/items/{made['id']}/")
    rows = list(AuditLog.objects.order_by("created_at").values_list("action", "label", "payload"))
    assert rows[0] == ("menu_item.created", "Kappa", {})
    assert rows[1] == ("menu_item.updated", "Kappa", {"changes": {"price": ["40", "45"]}})
    assert rows[-1][:2] == ("menu_item.deleted", "Kappa")
    AuditLog.objects.all().delete()
    shop.api.get(f"{API}/menu/items/")
    _post(shop, "/menu/items/", {"name": ""}, expect=400)
    assert not AuditLog.objects.exists()


def test_order_steps_are_logged(shop):
    AuditLog.objects.all().delete()
    order = _sell(shop, (shop.tea, 1))
    ticket = _post(shop, f"/orders/{order['id']}/send_kot/")
    shop.api.patch(f"{API}/kitchen/{ticket['id']}/", {"stage": "preparing"}, format="json")
    _post(shop, f"/orders/{order['id']}/transition/", {"status": "ready"})
    _post(shop, f"/orders/{order['id']}/collect_payment/", {"payment_mode": "UPI"})
    _post(shop, f"/orders/{order['id']}/cancel/")
    _post(shop, f"/orders/{order['id']}/cancel/")
    actions = list(AuditLog.objects.order_by("created_at").values_list("action", flat=True))
    assert actions == [
        "order.created", "order.sent_to_kitchen", "kitchen.stage_changed", "order.status_changed", "order.payment", "order.cancelled",
    ]
    assert set(AuditLog.objects.values_list("label", flat=True)) == {order["number"]}
    assert _last("order.payment").payload == {"paid": "10", "methods": {"UPI": "10"}, "left": "0"}


def test_log_hides_secrets_and_shows_the_real_address(shop):
    shop.api.credentials(**{**shop.api._credentials, "HTTP_X_FORWARDED_FOR": "1.2.3.4, 49.37.1.9"})
    _post(shop, "/menu/items/", {"name": "Dosa", "price": "40"})
    assert _last("menu_item.created").ip == "49.37.1.9"
    from apps.common.audit import plain

    assert plain({"password": "x", "pos_pin": "1234", "name": "a" * 500})["password"] == "hidden"
    assert plain({"pos_pin": "1234"}) == {"pos_pin": "hidden"}


def test_staff_cannot_read_the_whole_log(shop):
    assert _as(shop, "waiter").get(f"{API}/audit/").status_code == 403
    assert _as(shop, "manager").get(f"{API}/audit/").status_code == 200


# --- clocking in ---------------------------------------------------------------------------------


def _staffed(s, **extra):
    api = _as(s, "waiter")
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.filter(email__startswith="waiter-").latest("created_at")
    person = StaffProfile.objects.create(
        **{"restaurant": s.restaurant, "name": "Anil", "wage_type": "daily", "wage_amount": 600, "user": user, **extra}
    )
    conf = s.restaurant.settings
    conf.latitude, conf.longitude, conf.login_radius_m, conf.clock_needs_location = D("10"), D("76"), 100, True
    conf.save()
    return api, person


def test_a_waiter_clocks_in_only_at_the_restaurant(shop):
    api, person = _staffed(shop)
    _post(shop, "/staff/attendance/clock_in/", {}, expect=400, api=api)
    _post(shop, "/staff/attendance/clock_in/", FAR, expect=403, api=api)
    assert not Attendance.objects.exists()
    done = _post(shop, "/staff/attendance/clock_in/", PLACE, api=api)
    assert done["mark"] == "present" and done["punches"][0]["in_distance_m"] == "0.00"
    _post(shop, "/staff/attendance/clock_in/", PLACE, expect=400, api=api)
    assert api.get(f"{API}/staff/attendance/me/").data["clocked_in_at"]
    assert _last("attendance.clock_in").label == "Anil"
    _post(shop, "/staff/attendance/clock_out/", FAR, expect=403, api=api)
    _post(shop, "/staff/attendance/clock_out/", PLACE, api=api)
    _post(shop, "/staff/attendance/clock_out/", PLACE, expect=400, api=api)
    # Managing other people still needs the permission.
    assert api.get(f"{API}/staff/attendance/").status_code == 403
    assert DailyWageSettlement.objects.get().amount == 600


def test_a_login_without_a_staff_record_is_told_what_to_do(shop):
    api = _as(shop, "waiter")
    assert "link" in str(_post(shop, "/staff/attendance/clock_in/", PLACE, expect=400, api=api))
    assert api.get(f"{API}/staff/attendance/me/").data["staff"] is None


def test_two_shifts_add_up_and_short_days_are_half(shop, monkeypatch):
    conf = shop.restaurant.settings
    conf.half_day_under_hours = 4
    conf.save()
    api, person = _staffed(shop, wage_type="daily")
    noon = timezone.localtime().replace(hour=9, minute=0, second=0, microsecond=0)
    now = {"at": noon}
    monkeypatch.setattr("apps.staff.clock.timezone.now", lambda: now["at"])

    def go(way, hour):
        now["at"] = noon + timedelta(hours=hour)
        return _post(shop, f"/staff/attendance/clock_{way}/", PLACE, api=api)

    go("in", 0)
    out = go("out", 3)
    assert (out["mark"], out["hours"]) == ("half_day", "3.00")
    assert DailyWageSettlement.objects.get().amount == 300
    go("in", 5)
    out = go("out", 8)
    assert (out["mark"], out["hours"], len(out["punches"])) == ("present", "6.00", 2)
    assert DailyWageSettlement.objects.get().amount == 600


def test_corrected_times_change_hourly_pay_and_keep_the_reason(shop):
    api, person = _staffed(shop, wage_type="hourly", wage_amount=100)
    day = timezone.localdate() - timedelta(days=1)
    start = timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 9))
    record = Attendance.objects.create(restaurant=shop.restaurant, staff=person, date=day, check_in_at=start)
    path = f"/staff/attendance/{record.pk}/set_times/"
    body = {"check_in_at": start.isoformat(), "check_out_at": (start + timedelta(hours=5)).isoformat()}
    _post(shop, path, body, expect=400)
    _post(shop, path, {**body, "reason": "Forgot to clock out"}, expect=403, api=api)
    done = _post(shop, path, {**body, "reason": "Forgot to clock out"})
    assert done["hours"] == "5.00" and done["punches"][0]["note"] == "Forgot to clock out"
    assert DailyWageSettlement.objects.get().amount == 500
    entry = _last("attendance.times_changed").payload
    assert entry["reason"] == "Forgot to clock out" and entry["clock_out"] == ["none", "02:00 PM"]
    # Marked absent: the unapproved wage goes. An approved one would stay.
    shop.api.patch(f"{API}/staff/attendance/{record.pk}/", {"mark": "absent"}, format="json")
    assert not DailyWageSettlement.objects.exists()


def test_monthly_pay_by_days_clocked_in(shop):
    _, person = _staffed(shop, wage_type="monthly", wage_amount=26000)
    conf = shop.restaurant.settings
    conf.pay_by_clock, conf.month_working_days = True, 26
    conf.save()
    first = timezone.make_aware(timezone.datetime(2026, 3, 1, 9))
    for n, mark in enumerate(["present"] * 10 + ["half_day", "leave", "absent"]):
        start = first + timedelta(days=n)
        Attendance.objects.create(
            restaurant=shop.restaurant, staff=person, date=start.date(), mark=mark,
            check_in_at=start if mark in ("present", "half_day") else None,
            check_out_at=start + timedelta(hours=8) if mark in ("present", "half_day") else None,
        )
    run = _post(shop, "/staff/payroll/generate/", {"period": "2026-03"})
    slip = run["slips"][0]
    assert (slip["days_worked"], slip["hours_worked"], slip["gross"]) == ("11.50", "88.00", "11500.00")


def test_a_login_is_linked_to_one_person_here(shop):
    api, person = _staffed(shop)
    body = {"name": "Biju", "user": str(person.user_id)}
    assert "already used" in str(_post(shop, "/staff/employees/", body, expect=400))
    assert [row["role"] for row in _get(shop, "/staff/employees/logins/")] != []
    other = _shop("Counter Two")
    assert "does not belong" in str(_post(shop, "/staff/employees/", {"name": "Biju", "user": str(other.owner.pk)}, expect=400))
