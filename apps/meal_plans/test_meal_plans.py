"""Food subscriptions: money ahead is owed as food, and becomes a sale meal by meal."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from django.db import connection
from django.utils import timezone

from apps.accounting.cashbook import cashbook
from apps.accounting.test_money_flow import API, _assert_agree, _net, _order, _settings, _shop
from apps.accounting.test_people_and_bills import _as, _get, _post
from apps.customers.models import RestaurantCustomer
from apps.meal_plans import services
from apps.meal_plans.models import MealPayment, MealSubscription
from apps.orders.models import KitchenTicket, Order

pytestmark = pytest.mark.django_db
TODAY = timezone.localdate
SUBS = "/meal-plans/subscriptions"


def _setup(name="Meals One"):
    s = _shop(name)
    s.customer = RestaurantCustomer.objects.create(restaurant=s.restaurant, name="Beena", phone="9847000001")
    return s


@pytest.fixture
def shop():
    return _setup()


def _plan(s, **extra):
    dishes = [{"menu_item": str(s.meal.id), "quantity": 1}, {"menu_item": str(s.tea.id), "quantity": 1}]
    body = {"name": "Lunch", "period": "monthly", "basis": "meals", "price": "1000", "meals": 3, "dishes": dishes}
    return _post(s, "/meal-plans/plans/", {**body, **extra})


def _start(s, plan=None, paid="1000", **extra):
    plan = plan or _plan(s)
    body = {"customer": str(s.customer.id), "plan": plan["id"], **extra}
    if paid:
        body["payment"] = {"amount": paid, "method": "UPI"}
    return _post(s, f"{SUBS}/", body)


def _serve(s, sub, expect=None, **body):
    return _post(s, f"{SUBS}/{sub['id']}/serve/", body, expect=expect)


def _sub(sub):
    return MealSubscription.objects.get(pk=sub["id"])


def test_money_ahead_is_owed_then_becomes_a_sale_meal_by_meal(shop):
    sub = _start(shop)
    assert _net(shop) == {**_net(shop), "1030": 1000, "2500": -1000}
    assert "4100" not in _net(shop), "nothing is sold yet"
    _assert_agree(shop)
    stock = shop.rice.quantity

    served = _serve(shop, sub)
    order = Order.objects.get(pk=served["order"]["id"])
    assert (order.total, order.payment_status, order.payment_mode) == (D("333.33"), "paid", "Subscription")
    assert KitchenTicket.objects.filter(order=order).count() == 1
    shop.rice.refresh_from_db()
    assert shop.rice.quantity == stock - D("0.5")
    net = _net(shop)
    assert net["1030"] == 1000 and "1010" not in net, "serving a meal moves no money"
    assert net["2500"] == D("-666.67")
    assert net["4100"] + net["2210"] + net["2220"] == D("-333.33"), "GST is inside the meal price"
    _assert_agree(shop)

    _serve(shop, sub, expect=400)  # one a day
    _serve(shop, sub, extra=True)
    last = _serve(shop, sub, extra=True)
    assert last["status"] == "used_up" and last["meals_left"] == 0
    assert sum(Order.objects.values_list("total", flat=True)) == 1000, "the last meal takes the odd paisa"
    assert "2500" not in _net(shop)
    _serve(shop, sub, extra=True, expect=400)
    _assert_agree(shop)
    book = cashbook(shop.restaurant, date_from=TODAY(), date_to=TODAY())
    assert [(r["received"], r["category"]) for r in book["rows"] if r["received"]] == [(1000, "Food subscription")]


@pytest.mark.parametrize("quantities", [(1, 1), (2, 3), (3, 1), (7, 3)])
def test_shared_prices_add_up_to_the_meal(shop, quantities):
    prices = [(D("100"), D(quantities[0])), (D("20"), D(quantities[1]))]
    shared, over = services.share_price(prices, D("77.77"))
    assert sum(p * q for p, (_, q) in zip(shared, prices)) - over == D("77.77")
    assert min(shared) > 0 and 0 <= over < D("0.1")


def test_meals_cannot_run_ahead_of_the_money(shop):
    sub = _start(shop, paid="400")
    _serve(shop, sub)
    _serve(shop, sub, extra=True, expect=400)
    assert Order.objects.count() == 1, "a refused meal leaves nothing behind"
    _post(shop, f"{SUBS}/{sub['id']}/pay/", {"amount": "600.01"}, expect=400)
    pay = {"amount": "600", "request_id": str(uuid.uuid4())}
    _post(shop, f"{SUBS}/{sub['id']}/pay/", pay)
    assert D(_post(shop, f"{SUBS}/{sub['id']}/pay/", pay)["amount_paid"]) == 1000
    _serve(shop, sub, extra=True)
    _assert_agree(shop)


def test_cancelling_a_meal_gives_it_back(shop):
    sub = _start(shop)
    order = _serve(shop, sub)["order"]
    res = _post(shop, f"/orders/{order['id']}/cancel/")
    assert D(res["refund_due"]) == 0
    fresh = _sub(sub)
    assert (fresh.meals_used, fresh.amount_used, fresh.balance) == (0, 0, 1000)
    assert _net(shop)["2500"] == -1000 and "1010" not in _net(shop)
    _assert_agree(shop)
    _serve(shop, sub)  # allowed again today
    _assert_agree(shop)


def test_a_meal_is_never_refunded_in_cash(shop):
    sub = _start(shop)
    order = _serve(shop, sub)["order"]
    url = f"/orders/{order['id']}/refund/"
    _post(shop, url, {"refunds": [{"method": "Cash", "amount": "50"}], "reason": "Cold"}, expect=400)
    _post(shop, url, {"refunds": [{"method": "Subscription", "amount": "50"}], "reason": "Cold"})
    assert _sub(sub).balance == D("716.67") and _sub(sub).meals_used == 1
    _assert_agree(shop)
    _post(shop, url, {"reason": "All of it"})
    assert _sub(sub).balance == 1000
    _assert_agree(shop)


def test_rupee_plan_pays_part_of_a_bill(shop):
    plan = _plan(shop, basis="rupees", meals=None, price="150", dishes=[])
    sub = _start(shop, plan, paid="150")
    _serve(shop, sub, expect=400)
    bill = _order(shop, (shop.meal, 2))  # 210
    url = f"/orders/{bill.id}/collect_payment/"
    _post(shop, url, {"payments": [{"subscription": sub["id"], "amount": "160"}]}, expect=400)
    _post(shop, url, {"payments": [{"subscription": sub["id"], "amount": "150"}, {"method": "Cash", "amount": "60"}]})
    bill.refresh_from_db()
    assert (bill.payment_status, bill.payment_mode) == ("paid", "Subscription + Cash")
    assert _net(shop)["1010"] == 60 and "2500" not in _net(shop)
    _assert_agree(shop)
    _post(shop, f"/orders/{bill.id}/cancel/")
    bill.refresh_from_db()
    assert bill.refund_due == 60, "only the cash waits to be handed back"
    assert _sub(sub).balance == 150
    _assert_agree(shop)


def test_another_customers_or_shops_subscription_is_refused(shop):
    plan = _plan(shop, basis="rupees", meals=None, price="500", dishes=[])
    sub = _start(shop, plan, paid="500")
    other = RestaurantCustomer.objects.create(restaurant=shop.restaurant, name="Anu", phone="2")
    bill = _order(shop, customer=str(other.id))
    body = {"payments": [{"subscription": sub["id"], "amount": "10"}]}
    _post(shop, f"/orders/{bill.id}/collect_payment/", body, expect=400)
    rival = _setup("Meals Two")
    _post(rival, f"/orders/{_order(rival).id}/collect_payment/", body, expect=400)
    _post(rival, f"{SUBS}/", {"customer": str(shop.customer.id), "plan": plan["id"]}, expect=400)
    _post(rival, f"{SUBS}/{sub['id']}/pay/", {"amount": "1"}, expect=404)
    assert _post(rival, f"{SUBS}/serve-many/", {"subscriptions": [sub["id"]]})["results"] == []


def test_closing_gives_back_or_keeps_what_is_left(shop):
    sub = _start(shop)
    _serve(shop, sub)
    path = f"{SUBS}/{sub['id']}"
    _post(shop, f"{path}/close/", {"refund": {"amount": "700"}}, expect=400)
    body = {"refund": {"amount": "600", "request_id": str(uuid.uuid4())}, "reason": "Moved away"}
    closed = _post(shop, f"{path}/close/", body)
    _post(shop, f"{path}/close/", body)  # double click
    assert (closed["status"], D(closed["amount_kept"]), D(closed["balance"])) == ("closed", D("66.67"), 0)
    assert MealPayment.objects.count() == 2
    net = _net(shop)
    assert (net["1010"], net["4400"]) == (-600, D("-66.67")) and "2500" not in net
    _assert_agree(shop)
    _serve(shop, sub, extra=True, expect=400)
    _post(shop, f"{path}/reopen/")
    assert _sub(sub).balance == D("66.67") and "4400" not in _net(shop)
    refund = MealPayment.objects.get(kind="refund")
    _post(shop, f"{path}/undo-payment/", {"payment": str(refund.id)})
    assert _sub(sub).balance == D("666.67")
    paid = MealPayment.objects.get(kind="payment")
    _post(shop, f"{path}/undo-payment/", {"payment": str(paid.id)}, expect=400)
    _assert_agree(shop)
    story = _get(shop, f"{path}/history/")
    assert D(story["closing"]) == D("666.67")


def test_pause_moves_the_end_date_and_stops_meals(shop):
    sub = _start(shop)
    path, end = f"{SUBS}/{sub['id']}", date.fromisoformat(sub["end_on"])
    later = _post(shop, f"{path}/pause/", {"start_on": str(TODAY()), "end_on": str(TODAY() + timedelta(days=4))})
    assert (later["status"], later["end_on"]) == ("paused", str(end + timedelta(days=5)))
    _post(shop, f"{path}/pause/", expect=400)
    _serve(shop, sub, expect=400)
    back = _post(shop, f"{path}/resume/")  # came back the same day
    assert (back["status"], back["end_on"]) == ("active", str(end))
    _post(shop, f"{path}/pause/")
    _sub(sub).pauses.update(start_on=TODAY() - timedelta(days=3))
    assert _post(shop, f"{path}/resume/")["end_on"] == str(end + timedelta(days=3))


def test_expiry_and_renewal(shop):
    sub = _start(shop)
    MealSubscription.objects.filter(pk=sub["id"]).update(
        start_on=TODAY() - timedelta(days=40), end_on=TODAY() - timedelta(days=10)
    )
    _serve(shop, sub, expect=400)
    path = f"{SUBS}/{sub['id']}"
    assert _get(shop, f"{path}/")["status"] == "expired"
    body = {"payment": {"amount": "1000"}, "request_id": str(uuid.uuid4())}
    new = _post(shop, f"{path}/renew/", body)
    assert _post(shop, f"{path}/renew/", body)["id"] == new["id"]
    assert (new["start_on"], new["status"], str(new["renewed_from"])) == (str(TODAY()), "active", sub["id"])
    _post(shop, f"{path}/renew/", expect=400)
    assert _net(shop)["2500"] == -2000, "the old money is still the customer's"
    _assert_agree(shop)
    res = shop.api.patch(f"{API}{path}/", {"end_on": str(TODAY())}, format="json")
    assert res.data["status"] == "active"
    _serve(shop, sub)
    running = _post(shop, f"{SUBS}/{new['id']}/renew/")
    assert running["start_on"] == str(date.fromisoformat(new["end_on"]) + timedelta(days=1))
    assert running["status"] == "upcoming"


def test_month_ends_on_the_day_before():
    from types import SimpleNamespace as N

    def last(period, start, days=None):
        return services.last_day(N(period=period, days=days), start)

    assert last("monthly", date(2026, 1, 1)) == date(2026, 1, 31)
    assert last("monthly", date(2026, 1, 31)) == date(2026, 2, 27)
    assert last("weekly", date(2026, 1, 1)) == date(2026, 1, 7)
    assert last("daily", date(2026, 1, 1)) == date(2026, 1, 1)
    assert last("custom", date(2026, 1, 1), 10) == date(2026, 1, 10)


def test_serving_many_reports_the_ones_that_failed(shop):
    good, unpaid = _start(shop), _start(shop, paid=None)
    body = {"subscriptions": [good["id"], unpaid["id"]], "request_id": str(uuid.uuid4())}
    first = _post(shop, f"{SUBS}/serve-many/", body)
    assert first["served"] == 1 and len([r for r in first["results"] if "problem" in r]) == 1
    _post(shop, f"{SUBS}/serve-many/", body)
    assert Order.objects.count() == 1


def test_who_may_do_what(shop):
    plan = _plan(shop)
    cashier, waiter = _as(shop, "cashier"), _as(shop, "waiter")
    _post(shop, "/meal-plans/plans/", {"name": "x", "price": 5, "meals": 1}, api=cashier, expect=400)
    terms = {"customer": str(shop.customer.id), "plan": plan["id"]}
    _post(shop, f"{SUBS}/", {**terms, "price": "10"}, api=cashier, expect=400)
    sub = _post(shop, f"{SUBS}/", terms, api=cashier)
    _post(shop, f"{SUBS}/{sub['id']}/pay/", {"amount": "10"}, api=waiter, expect=403)
    _post(shop, f"{SUBS}/{sub['id']}/pay/", {"amount": "1000"}, api=cashier)
    _post(shop, f"{SUBS}/{sub['id']}/serve/", api=waiter)
    _post(shop, f"{SUBS}/{sub['id']}/close/", api=cashier, expect=403)
    res = cashier.patch(f"{API}{SUBS}/{sub['id']}/", {"price": "1", "amount_paid": "5000"}, format="json")
    assert D(res.data["price"]) == 1000 and D(res.data["amount_paid"]) == 1000


def test_shops_with_tax_on_top_or_no_tax_charge_the_same_meal(shop):
    _settings(shop, tax_enabled=False)
    sub = _start(shop)
    order = Order.objects.get(pk=_serve(shop, sub)["order"]["id"])
    assert (order.total, order.tax) == (D("333.33"), 0)
    _assert_agree(shop)


def test_the_list_does_not_query_per_row(shop, django_assert_max_num_queries):
    plan = _plan(shop)
    for _ in range(6):
        _serve(shop, _start(shop, plan))
    with django_assert_max_num_queries(14):
        rows = _get(shop, f"{SUBS}/?show=open")
    assert len(rows) == 6 and {r["meals_today"] for r in rows} == {1}
    figures = _get(shop, f"{SUBS}/summary/")
    assert figures["active"] == 6 and D(figures["unused_money"]) == D("4000.02")


@pytest.mark.django_db(transaction=True)
def test_two_screens_serving_the_last_meal_serve_it_once():
    s = _setup("Meals Race")
    sub = _start(s, _plan(s, meals=1))

    def go(_):
        try:
            return s.api.post(f"{API}{SUBS}/{sub['id']}/serve/", {"extra": True}, format="json").status_code
        finally:
            connection.close()

    with ThreadPoolExecutor(4) as pool:
        codes = sorted(pool.map(go, range(4)))
    assert codes == [200, 400, 400, 400]
    assert Order.objects.count() == 1 and _sub(sub).meals_used == 1
    _assert_agree(s)
