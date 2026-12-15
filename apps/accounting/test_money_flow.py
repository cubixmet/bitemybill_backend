"""Payments, GST, the cashbook and the books. Each test ends by comparing the books with the records."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounting import books
from apps.accounting.models import Account, JournalEntry
from apps.accounting.services import trial_balance
from apps.billing.services import provision_restaurant
from apps.expenses.models import ExpenseCategory
from apps.inventory.models import InventoryItem, StockReturn, Supplier, Unit
from apps.menu.models import MenuItem
from apps.orders.models import Order, OrderPayment
from apps.orders.services import cancel_order, collect_payment, create_order, refund_order, send_kot
from apps.orders.tax import tax_breakdown
from apps.production.models import Recipe, RecipeIngredient
from apps.restaurants.models import RestaurantMembership, Role
from apps.staff.models import StaffProfile

User = get_user_model()
pytestmark = pytest.mark.django_db
API = "/api/v1"


def _client(restaurant, user):
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}", HTTP_X_RESTAURANT_ID=str(restaurant.id)
    )
    return client


def _shop(name="Money One"):
    owner = User.objects.create_user(email=f"{name.replace(' ', '')}@test.com", password="demo1234", user_kind="staff")
    restaurant = provision_restaurant(owner=owner, name=name)
    kg, _ = Unit.objects.get_or_create(code="kg", defaults={"name": "Kilogram", "kind": "mass", "to_base": 1})
    s = SimpleNamespace(restaurant=restaurant, owner=owner, api=_client(restaurant, owner), kg=kg)
    body = {"name": "Rice", "unit": str(kg.id), "cost": "60", "opening_quantity": "10"}
    res = s.api.post(f"{API}/inventory/items/", body, format="json")
    assert res.status_code == 201, res.data
    s.rice = InventoryItem.objects.get(pk=res.data["id"])
    s.supplier = Supplier.objects.create(restaurant=restaurant, name="Nila")
    recipe = Recipe.objects.create(restaurant=restaurant, name="Rice bowl", yield_qty=1, prep_type="Made to Order")
    RecipeIngredient.objects.create(recipe=recipe, inventory_item=s.rice, quantity=D("0.5"), unit_code="kg")
    s.meal = MenuItem.objects.create(restaurant=restaurant, name="Meals", price=100, recipe=recipe)
    s.tea = MenuItem.objects.create(restaurant=restaurant, name="Tea", price=20)
    return s


@pytest.fixture
def shop():
    return _shop()


def _settings(s, **values):
    for name, value in values.items():
        setattr(s.restaurant.settings, name, value)
    s.restaurant.settings.save()


def _order(s, *lines, **extra):
    rows = [{"menu_item": str(dish.id), "quantity": qty} for dish, qty in (lines or [(s.meal, 1)])]
    return create_order(
        restaurant=s.restaurant, user=s.owner, data={"order_type": "takeaway", "items": rows, **extra}
    )


def _net(s):
    """Debit balance by account code, leaving out the zeros."""
    result = trial_balance(s.restaurant)
    assert result["balanced"]
    net = {row["code"]: row["debit"] - row["credit"] for row in result["rows"]}
    return {code: amount for code, amount in net.items() if amount}


def _assert_agree(s):
    """The books must say the same as the shop's records, and a check must find nothing to add."""
    _net(s)
    status = books.books_status(s.restaurant)
    assert status["ok"], [check for check in status["checks"] if not check["ok"]]
    today = timezone.localdate()
    again = books.check_books(s.restaurant, date_from=today - timedelta(days=5), date_to=today)
    assert (again["count"], again["problems"]) == (0, [])


# --- payments ------------------------------------------------------------------------------------


def test_split_payment_goes_to_each_account(shop):
    order = _order(shop)  # 100 + 5% = 105
    lines = [{"method": "Cash", "amount": "50"}, {"method": "UPI", "amount": "30"}, {"method": "Card", "amount": "25"}]
    res = shop.api.post(f"{API}/orders/{order.id}/collect_payment/", {"payments": lines}, format="json")
    assert res.status_code == 200, res.data
    assert (res.data["payment_status"], res.data["payment_mode"]) == ("paid", "Cash + UPI + Card")
    assert len(res.data["payments"]) == 3
    net = _net(shop)
    assert (net["1010"], net["1030"], net["1040"]) == (50, 30, 25)
    assert "1100" not in net
    _assert_agree(shop)


def test_part_payment_leaves_a_balance_and_does_not_finish_the_order(shop):
    order = _order(shop, order_type="dine_in")
    url = f"{API}/orders/{order.id}/collect_payment/"
    first = shop.api.post(url, {"payments": [{"method": "Cash", "amount": "40"}]}, format="json").data
    assert (first["payment_status"], D(first["balance"]), first["status"]) == ("partial", 65, "pending")
    too_much = shop.api.post(url, {"payments": [{"method": "Cash", "amount": "65.01"}]}, format="json")
    assert too_much.status_code == 400
    rest = shop.api.post(url, {"payment_mode": "UPI"}, format="json").data
    assert (rest["payment_status"], rest["status"], D(rest["amount_paid"])) == ("paid", "completed", 105)
    _assert_agree(shop)


@pytest.mark.parametrize("amount", ["0", "-5", "abc", "NaN", "1.234"])
def test_bad_payment_amounts_are_refused(shop, amount):
    url = f"{API}/orders/{_order(shop).id}/collect_payment/"
    assert shop.api.post(url, {"payments": [{"method": "Cash", "amount": amount}]}, format="json").status_code == 400
    assert OrderPayment.objects.count() == 0


def test_same_payment_request_is_recorded_once(shop):
    order = _order(shop)
    body = {"payments": [{"method": "Cash", "amount": "40"}], "request_id": str(uuid.uuid4())}
    for _ in range(2):
        assert shop.api.post(f"{API}/orders/{order.id}/collect_payment/", body, format="json").status_code == 200
    assert OrderPayment.objects.filter(order=order).count() == 1
    other = shop.api.post(f"{API}/orders/{_order(shop).id}/collect_payment/", body, format="json")
    assert other.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_simultaneous_payments_never_take_more_than_the_bill():
    s = _shop("Money Race")
    order = _order(s)

    def pay(_):
        try:
            collect_payment(Order.objects.get(pk=order.pk), user=s.owner, payments=[{"method": "Cash", "amount": D(60)}])
            return "ok"
        except ValidationError:
            return "refused"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(pay, range(5)))
    assert results.count("ok") == 1
    assert _net(s)["1010"] == 60
    _assert_agree(s)


def test_refund_lowers_the_sale_and_its_tax(shop):
    order = _order(shop)
    collect_payment(order, "Cash", shop.owner)
    url = f"{API}/orders/{order.id}/refund/"
    body = {"refunds": [{"method": "Cash", "amount": "21"}]}
    assert shop.api.post(url, body, format="json").status_code == 400  # a reason is needed
    res = shop.api.post(url, {**body, "reason": "Cold food"}, format="json")
    assert res.status_code == 200, res.data
    assert (res.data["payment_status"], D(res.data["returned_amount"]), D(res.data["balance"])) == ("paid", 21, 0)
    net = _net(shop)
    assert (net["1010"], net["4900"], net["2210"], net["2220"]) == (84, 20, D("-2"), D("-2"))
    assert shop.api.post(url, {"refunds": [{"amount": "85"}], "reason": "x"}, format="json").status_code == 400
    today = timezone.localdate()
    outward = shop.api.get(f"{API}/accounting/gst/?from={today}&to={today}").data["outward"]
    assert (D(outward["taxable_value"]), D(outward["total_tax"])) == (80, 4)
    _assert_agree(shop)


def test_cancelled_paid_order_waits_for_its_refund(shop):
    order = _order(shop)
    collect_payment(order, "UPI", shop.owner)
    cancel_order(order, user=shop.owner)
    assert (order.refund_due, order.balance) == (105, 0)
    assert _net(shop)["1100"] == -105  # the shop owes the customer
    _assert_agree(shop)
    refund_order(order, method="UPI", user=shop.owner)
    assert (order.payment_status, order.refund_due, order.returned_amount) == ("refunded", 0, 0)
    assert not {"1100", "1030", "4100", "2210"} & set(_net(shop))
    _assert_agree(shop)


def test_cashier_can_take_money_but_not_give_it_back(shop):
    cashier = User.objects.create_user(email="cashier@test.com", password="demo1234", user_kind="staff")
    RestaurantMembership.objects.create(restaurant=shop.restaurant, user=cashier, role=Role.objects.get(code="cashier"))
    api = _client(shop.restaurant, cashier)
    order = _order(shop)
    assert api.post(f"{API}/orders/{order.id}/collect_payment/", {"payment_mode": "Cash"}, format="json").status_code == 200
    assert api.post(f"{API}/orders/{order.id}/refund/", {"reason": "x"}, format="json").status_code == 403


def test_free_order_is_settled_without_a_payment(shop):
    order = _order(shop, discount="100")
    collect_payment(order, "Cash", shop.owner)
    assert (order.payment_status, order.payments.count()) == ("paid", 0)
    with pytest.raises(ValidationError):
        collect_payment(order, "Cash", shop.owner)


def test_account_of_another_restaurant_is_refused(shop):
    other = _shop("Money Two")
    foreign = books.payment_account(other.restaurant, "Cash")
    line = {"method": "Cash", "amount": "10", "account": str(foreign.id)}
    url = f"{API}/orders/{_order(shop).id}/collect_payment/"
    assert shop.api.post(url, {"payments": [line]}, format="json").status_code == 400


@pytest.mark.django_db(transaction=True)
def test_double_tap_on_a_new_order_makes_one_order():
    s = _shop("Money Tap")
    request = uuid.uuid4()

    def send(_):
        try:
            return _order(s, request_id=request).pk
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(send, range(4)))) == 1
    assert Order.objects.count() == 1
    with pytest.raises(ValidationError):
        create_order(restaurant=s.restaurant, user=None, data={"request_id": request})


# --- GST -----------------------------------------------------------------------------------------


def test_each_dish_uses_its_own_rate_and_parts_add_up(shop):
    shop.tea.tax_rate = D("18")
    shop.tea.hsn_code = "996331"
    shop.tea.save()
    order = _order(shop, (shop.meal, 1), (shop.tea, 1), discount="10")
    rows = {D(row["rate"]): row for row in order.tax_lines}
    assert (D(rows[D(5)]["taxable"]), D(rows[D(5)]["tax"])) == (D("91.67"), D("4.58"))
    assert (D(rows[D(18)]["taxable"]), D(rows[D(18)]["tax"])) == (D("18.33"), D("3.30"))
    assert order.total == D("117.88")
    assert order.items.get(menu_item=shop.tea).hsn_code == "996331"
    _assert_agree(shop)


def test_inclusive_price_keeps_the_total(shop):
    _settings(shop, tax_inclusive=True)
    order = _order(shop)
    assert (order.total, order.tax) == (100, D("4.76"))
    _assert_agree(shop)


def test_half_a_paisa_rounds_up_in_inclusive_prices():
    assert tax_breakdown([(D("12"), D("2933.70"))], D("0"), True)[0]["tax"] == D("314.33")


def test_gst_off_means_no_tax_even_on_a_dish_with_a_rate(shop):
    shop.tea.tax_rate = D("18")
    shop.tea.save()
    res = shop.api.patch(f"{API}/restaurants/current/settings/", {"tax_enabled": False}, format="json")
    assert res.status_code == 200, res.data
    shop.restaurant.refresh_from_db()
    assert _order(shop, (shop.tea, 1)).tax == 0
    public = APIClient().get(f"{API}/storefront/{shop.restaurant.slug}/")
    assert public.status_code == 200
    assert (public.data["settings"]["tax_enabled"], public.data["settings"]["tax_rate"]) == (False, 0)
    menu = APIClient().get(f"{API}/storefront/{shop.restaurant.slug}/menu/")
    assert {row["tax_rate"] for row in menu.data["items"]} == {0}
    today = timezone.localdate()
    assert shop.api.get(f"{API}/accounting/gst/?from={today}&to={today}").data["enabled"] is False


def test_gstin_is_checked(shop):
    url = f"{API}/restaurants/current/settings/"
    assert shop.api.patch(url, {"gstin": "12345"}, format="json").status_code == 400
    assert shop.api.patch(url, {"gstin": "32abcde1234f1z5"}, format="json").data["gstin"] == "32ABCDE1234F1Z5"
    assert shop.api.patch(url, {"tax_rate": "101"}, format="json").status_code == 400
    shop.api.patch(url, {"books_started_at": None}, format="json")
    shop.restaurant.settings.refresh_from_db()
    assert shop.restaurant.settings.books_started_at is not None


# --- stock, purchases, staff and expenses --------------------------------------------------------


def _buy(s, *, tax="0", credit=True, cost="80"):
    body = {
        "supplier": str(s.supplier.id),
        "tax_rate": tax,
        "is_credit": credit,
        "lines": [{"item": str(s.rice.id), "quantity": "5", "unit_cost": cost}],
    }
    po = s.api.post(f"{API}/inventory/purchases/", body, format="json")
    assert po.status_code == 201, po.data
    res = s.api.post(f"{API}/inventory/purchases/{po.data['id']}/receive/")
    assert res.status_code == 200, res.data
    return res.data


def test_stock_value_follows_every_movement(shop):
    assert _net(shop) == {"1200": 600, "3300": -600}
    order = _order(shop)
    send_kot(order, shop.owner)
    assert (_net(shop)["5100"], _net(shop)["1200"]) == (30, 570)
    _buy(shop)  # 9.5 kg go from 60 to 80, and 5 kg come in
    net = _net(shop)
    assert (net["1200"], net["5500"], net["2100"]) == (1160, -190, -400)
    cancel_order(order, user=shop.owner)
    _assert_agree(shop)
    adjust = shop.api.post(f"{API}/inventory/items/{shop.rice.id}/adjust/", {"quantity": "-1"}, format="json")
    assert adjust.status_code in (200, 201), adjust.data
    assert shop.api.patch(f"{API}/inventory/items/{shop.rice.id}/", {"cost": "75.5"}, format="json").status_code == 200
    _assert_agree(shop)


@pytest.mark.parametrize("claim,account", [(False, "5150"), (True, "1300")])
def test_purchase_tax_payment_and_return(shop, claim, account):
    _settings(shop, claim_input_tax=claim)
    po = _buy(shop, tax="5")
    assert (_net(shop)[account], _net(shop)["2100"]) == (20, -420)
    pay = shop.api.post(
        f"{API}/inventory/purchases/{po['id']}/settle/", {"amount": "100", "method": "Bank transfer"}, format="json"
    )
    assert pay.status_code in (200, 201), pay.data
    assert (_net(shop)["1020"], _net(shop)["2100"]) == (-100, -320)
    _assert_agree(shop)
    body = {"item": str(shop.rice.id), "purchase": po["id"], "quantity": "1", "reason": "Wet bag"}
    ret = shop.api.post(f"{API}/inventory/returns/", body, format="json")
    assert ret.status_code == 201, ret.data
    for step in ("approve", "credit"):
        res = shop.api.post(f"{API}/inventory/returns/{ret.data['id']}/{step}/", {}, format="json")
        assert res.status_code == 200, res.data
        _assert_agree(shop)
    assert StockReturn.objects.get().status == "credited"
    assert _net(shop)[account] == 16


def test_cash_purchase_is_paid_once(shop):
    _buy(shop, credit=False)
    net = _net(shop)
    assert net["1010"] == -400 and "2100" not in net
    _assert_agree(shop)


def test_expense_edit_and_delete_correct_the_books(shop):
    rent = ExpenseCategory.objects.filter(restaurant=shop.restaurant, name__icontains="rent").first()
    rent = rent or ExpenseCategory.objects.create(restaurant=shop.restaurant, name="Rent")
    url = f"{API}/expenses/"
    body = {"category": str(rent.id), "payee": "Landlord", "amount": "500", "date": str(timezone.localdate())}
    made = shop.api.post(url, {**body, "method": "Cash"}, format="json")
    assert made.status_code == 201, made.data
    assert (_net(shop)["6100"], _net(shop)["1010"]) == (500, -500)
    row = f"{url}{made.data['id']}/"
    assert shop.api.patch(row, {"amount": "450", "method": "UPI"}, format="json").status_code == 200
    net = _net(shop)
    assert (net["6100"], net["1030"]) == (450, -450) and "1010" not in net
    assert shop.api.delete(row).status_code == 204
    assert "6100" not in _net(shop) and "1030" not in _net(shop)
    assert JournalEntry.objects.filter(source_type="expense").count() == 3
    assert shop.api.post(url, {**body, "amount": "-5"}, format="json").status_code == 400


def test_wage_is_owed_when_approved_and_cleared_when_paid(shop):
    staff = StaffProfile.objects.create(restaurant=shop.restaurant, name="Anu")
    today = str(timezone.localdate())
    made = shop.api.post(f"{API}/staff/wages/", {"staff": str(staff.id), "date": today, "amount": "700"}, format="json")
    assert made.status_code == 201, made.data
    assert "2300" not in _net(shop)
    assert shop.api.post(f"{API}/staff/wages/approve_all/", {}, format="json").status_code == 200
    assert (_net(shop)["6300"], _net(shop)["2300"]) == (700, -700)
    paid = shop.api.post(f"{API}/staff/wages/{made.data['id']}/settle/", {"amount": "300", "method": "Cash"}, format="json")
    assert paid.status_code == 200, paid.data
    assert (_net(shop)["2300"], _net(shop)["1010"]) == (-400, -300)
    _assert_agree(shop)


# --- starting the books --------------------------------------------------------------------------


def test_shop_with_history_starts_from_its_true_position(shop):
    _settings(shop, books_started_at=None)
    JournalEntry.objects.all().delete()
    unpaid, paid = _order(shop), _order(shop)
    collect_payment(paid, "Cash", shop.owner)
    _buy(shop, cost="60")
    assert JournalEntry.objects.count() == 0  # nothing is posted before the start
    assert shop.api.post(f"{API}/accounting/sync/", {}, format="json").status_code == 400
    res = shop.api.post(f"{API}/accounting/start/", {"cash": "2500", "bank": "10000"}, format="json")
    assert res.status_code == 201, res.data
    assert res.data["ok"] is True
    net = _net(shop)
    assert (net["1010"], net["1020"], net["1100"], net["2100"]) == (2500, 10000, 105, -300)
    assert shop.api.post(f"{API}/accounting/start/", {"cash": "1"}, format="json").status_code == 400
    shop.restaurant.refresh_from_db()
    # Old records that change later are booked only for the change.
    for order in (unpaid, paid):
        order.refresh_from_db()
        order.restaurant = shop.restaurant
    collect_payment(unpaid, "Cash", shop.owner)
    assert _net(shop)["1010"] == 2605
    refund_order(unpaid, refunds=[{"method": "Cash", "amount": D("21")}], reason="Cold", user=shop.owner)
    _assert_agree(shop)
    cancel_order(paid, user=shop.owner)
    _assert_agree(shop)
    cancel_order(unpaid, user=shop.owner)
    _assert_agree(shop)


def test_a_books_fault_never_stops_a_sale(shop, monkeypatch):
    from apps.notifications.models import Notification

    def broken(record, start):
        raise RuntimeError("broken")

    monkeypatch.setitem(books.RULES, "order", broken)
    order = _order(shop)
    assert Order.objects.filter(pk=order.pk).exists()
    assert Notification.objects.filter(restaurant=shop.restaurant, kind="books_problem").count() == 1
    assert not books.books_status(shop.restaurant)["ok"]
    monkeypatch.undo()
    res = shop.api.post(f"{API}/accounting/sync/", {}, format="json")
    assert (res.status_code, res.data["count"]) == (200, 1)
    _assert_agree(shop)


# --- cashbook and closing ------------------------------------------------------------------------


def _cash_entry(s, **body):
    body = {"kind": "owner_in", "amount": "1000", "account": str(_account(s, "1010")), **body}
    return s.api.post(f"{API}/accounting/cashbook/", body, format="json")


def _account(s, code):
    books.ensure_chart_of_accounts(s.restaurant)
    return Account.objects.get(restaurant=s.restaurant, code=code).id


def _cashbook(s, **params):
    res = s.api.get(f"{API}/accounting/cashbook/", params)
    assert res.status_code == 200, getattr(res, "data", res.content)
    return res.data


def test_cashbook_shows_money_not_sales(shop):
    _order(shop)  # unpaid, so no money moved
    paid = _order(shop)
    collect_payment(paid, user=shop.owner, payments=[{"method": "Cash", "amount": D(60)}, {"method": "UPI", "amount": D(45)}])
    book = _cashbook(shop)
    assert (book["received"], book["paid"], book["closing"]) == (105, 0, 105)
    assert {row["category"] for row in book["rows"]} == {"Customer payment"}
    request = str(uuid.uuid4())
    for _ in range(2):
        assert _cash_entry(shop, request_id=request).status_code == 201
    to_bank = {"kind": "transfer", "amount": "500", "to_account": str(_account(shop, "1020"))}
    moved = _cash_entry(shop, **to_bank)
    assert moved.status_code == 201, moved.data
    book = _cashbook(shop)
    closing = {row["kind"]: row["closing"] for row in book["accounts"]}
    assert (closing["cash"], closing["bank"], closing["upi"]) == (560, 500, 45)
    assert book["rows"][-1]["balance"] == closing[next(a["kind"] for a in book["accounts"] if a["id"] == book["rows"][-1]["account"])]
    assert shop.api.post(f"{API}/accounting/cashbook/{moved.data['id']}/undo/").status_code == 201
    assert shop.api.post(f"{API}/accounting/cashbook/{moved.data['id']}/undo/").status_code == 400
    assert {row["kind"]: row["closing"] for row in _cashbook(shop)["accounts"]}["cash"] == 1060
    tomorrow = timezone.localdate() + timedelta(days=1)
    later = _cashbook(shop, **{"from": str(tomorrow), "to": str(tomorrow)})
    assert (later["opening"], later["rows"]) == (1105, [])


@pytest.mark.parametrize(
    "body", [{"amount": "0"}, {"amount": "x"}, {"kind": "gift"}, {"kind": "transfer"}, {"date": "2999-01-01"}, {"account": "x"}]
)
def test_bad_cash_entries_are_refused(shop, body):
    assert _cash_entry(shop, **body).status_code == 400


def test_automatic_entries_are_corrected_at_their_source(shop):
    _order(shop)
    entry = JournalEntry.objects.get(source_type="order")
    assert shop.api.post(f"{API}/accounting/journals/{entry.id}/reverse/").status_code == 400
    assert shop.api.post(f"{API}/accounting/cashbook/{entry.id}/undo/").status_code == 400


def test_cashbook_file_is_safe_to_open(shop):
    _cash_entry(shop, note="=1+1")
    today = timezone.localdate()
    res = shop.api.get(f"{API}/accounting/cashbook/?from={today}&to={today}&export=csv")
    assert res.status_code == 200 and "1000.00" in res.content.decode("utf-8-sig")


def test_closing_a_day_books_the_difference_and_locks_it(shop):
    today = timezone.localdate()
    _cash_entry(shop)
    url = f"{API}/accounting/closings/"
    assert shop.api.get(f"{url}position/?date={today}").data["expected"] == 1000
    assert shop.api.post(url, {"date": str(today), "counted": "980"}, format="json").status_code == 400
    closed = shop.api.post(url, {"date": str(today), "counted": "980", "note": "Short"}, format="json")
    assert closed.status_code == 201, closed.data
    assert (_net(shop)["1010"], _net(shop)["6910"]) == (980, 20)
    assert shop.api.post(url, {"date": str(today), "counted": "980"}, format="json").status_code == 400
    assert _cash_entry(shop).status_code == 400
    lines = [{"account_code": "1010", "debit": 1}, {"account_code": "4400", "credit": 1}]
    manual = shop.api.post(f"{API}/accounting/journals/", {"date": str(today), "lines": lines}, format="json")
    assert manual.status_code == 400
    # A sale after closing is never lost. It goes into the next open day.
    collect_payment(_order(shop), "Cash", shop.owner)
    assert JournalEntry.objects.get(source_type="orderpayment").date == today + timedelta(days=1)
    reopened = shop.api.post(f"{url}{closed.data['id']}/reopen/")
    assert reopened.status_code == 200, reopened.data
    assert _net(shop)["1010"] == 1000 and "6910" not in _net(shop)
    assert books.balances(shop.restaurant, ["1010"])["1010"] == 1105  # with tomorrow's entry
    assert _cash_entry(shop).status_code == 201
    _assert_agree(shop)


def test_statement_lines_can_be_ticked(shop):
    collect_payment(_order(shop), "UPI", shop.owner)
    upi = str(_account(shop, "1030"))
    row = _cashbook(shop, account=upi)["rows"][0]
    res = shop.api.post(f"{API}/accounting/cashbook/match/", {"lines": [row["id"]]}, format="json")
    assert res.data == {"updated": 1}
    assert {a["kind"]: a["unmatched"] for a in _cashbook(shop)["accounts"]}["upi"] == 0
    other = _shop("Money Three")
    assert other.api.post(f"{API}/accounting/cashbook/match/", {"lines": [row["id"]]}, format="json").data == {"updated": 0}


def test_profit_and_loss_balance_sheet_and_ledger_use_the_same_figures(shop):
    order = _order(shop)
    collect_payment(order, "Cash", shop.owner)
    today = timezone.localdate()
    pnl = shop.api.get(f"{API}/accounting/profit-and-loss/?from={today}&to={today}").data
    assert (pnl["sales"], pnl["cost_of_sales"], pnl["gross_profit"], pnl["net_profit"]) == (100, 30, 70, 70)
    assert shop.api.get(f"{API}/accounting/balance-sheet/").data["balanced"] is True
    cash = _account(shop, "1010")
    ledger = shop.api.get(f"{API}/accounting/accounts/{cash}/ledger/?from={today + timedelta(days=1)}").data
    assert (ledger["opening_balance"], ledger["closing_balance"]) == (105, 105)
    assert shop.api.delete(f"{API}/accounting/accounts/{cash}/").status_code == 400
