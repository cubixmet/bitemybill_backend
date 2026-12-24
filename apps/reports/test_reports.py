"""Every report is compared with the books, or with another report that shows the same figure."""

from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone

from apps.accounting.test_money_flow import API, _net, _order, _settings
from apps.accounting.test_people_and_bills import _as, _get, _post
from apps.inventory.models import InventoryItem
from apps.inventory.services import set_item_cost
from apps.meal_plans.test_meal_plans import _plan, _serve, _setup, _start
from apps.menu.models import DishCostRecord, MenuCategory
from apps.orders.models import Order
from apps.reports.food_cost import record_costs
from apps.reports.periods import buckets, previous

pytestmark = pytest.mark.django_db
TODAY = timezone.localdate


@pytest.fixture
def shop():
    return _setup("Reports One")


def _pay(s, order, *lines):
    _post(s, f"/orders/{order.id}/collect_payment/", {"payments": [{"method": m, "amount": a} for m, a in lines]})


def _busy_day(s):
    """A discount, a refund, a cancelled order, a credit sale, a subscription meal and some waste."""
    first = _order(s, (s.meal, 2), (s.tea, 1), discount="20")  # 220 - 20 = 200, + 5% = 210
    _pay(s, first, ("Cash", "110"), ("UPI", "100"))
    _post(s, f"/orders/{first.id}/refund/", {"refunds": [{"method": "Cash", "amount": "21"}], "reason": "Cold"})
    gone = _order(s)
    _post(s, f"/orders/{gone.id}/cancel/")
    s.customer.credit_enabled = True
    s.customer.save()
    later = _order(s)
    _post(s, f"/orders/{later.id}/collect_payment/", {"on_credit": True, "customer": str(s.customer.id)})
    _serve(s, _start(s))
    waste = _post(s, f"/inventory/items/{s.rice.id}/waste/", {"quantity": "1", "reason": "spoiled"})
    _post(s, f"/inventory/waste-entries/{waste['id']}/approve/")


def test_sales_and_profit_reports_agree_with_the_books(shop):
    _busy_day(shop)
    sales, profit = _get(shop, "/reports/sales/"), _get(shop, "/reports/profit/")
    total, net = sales["total"], _net(shop)
    assert total["orders"] == 3 and sales["cancelled"]["orders"] == 1
    books_sales = -sum(net.get(code, D(0)) for code in ("4100", "4300", "4900"))
    assert total["sales"] == profit["sales"] == books_sales
    assert total["tax"] == -(net["2210"] + net["2220"])
    assert total["returned"] == 21 and total["discount"] == profit["discounts"] >= 20
    assert total["on_credit"] == net["1100"] == 105
    assert sum(row["sales"] for row in sales["trend"]) == total["sales"]
    assert sum(row["sales"] for row in sales["hours"]) == total["sales"]
    assert sum(row["sales"] for row in sales["order_types"]) == total["sales"]
    assert sum(row["net_profit"] for row in profit["trend"]) == profit["net_profit"]
    assert profit["gross_profit"] == profit["sales"] - net["5100"] - net["5300"]
    assert profit["net_profit"] == profit["operating_profit"] + profit["other_income"]

    money = profit["money"]
    assert money["paid_by_subscription"] == D("333.33")
    assert money["total_received"] == 1210, "cash, UPI and the whole advance, but not the meal or the credit sale"
    methods = {row["method"]: row["amount"] for row in sales["payments"]}
    assert methods == {"UPI": 100, "Cash": 89, "Subscription": D("333.33")}


def test_costs_move_profit_one_step_at_a_time(shop):
    _pay(shop, _order(shop, (shop.meal, 2)), ("Cash", "210"))
    category = _post(shop, "/expenses/categories/", {"name": "Rent"})
    _post(shop, "/expenses/bills/", {"category": category["id"], "payee": "Owner", "amount": "50", "due_date": str(TODAY())})
    report = _get(shop, "/reports/profit/")
    assert (report["sales"], report["cost_of_sales"], report["gross_profit"]) == (200, 60, 140)
    assert (report["operating_profit"], report["net_profit"]) == (90, 90)
    assert (report["gross_margin"], report["net_margin"]) == (70, 45)
    spent = _get(shop, "/reports/expenses/")
    assert spent["total"] == 50 == spent["unpaid_bills"]
    assert [(c["name"], c["amount"]) for c in spent["categories"]] == [("Rent", 50)]


def _dish(report, name):
    return next(row for row in report["dishes"] if row["name"] == name)


def test_food_cost_flags(shop):
    _pay(shop, _order(shop, (shop.meal, 2), (shop.tea, 1)), ("Cash", "231"))
    report = _get(shop, "/reports/food-cost/")
    meal, tea = _dish(report, "Meals"), _dish(report, "Tea")
    assert (meal["cost"], meal["food_cost_pct"], meal["flags"]) == (30, 30, [])
    assert meal["actual_cost"] == 60 and meal["sold"] == 2
    assert (tea["cost"], tea["food_cost_pct"], tea["flags"]) == (None, None, ["missing"])
    assert report["total"]["food_cost_pct"] == 30, "tea is left out, not counted as free"
    assert report["total"]["sales_without_cost"] == 1

    DishCostRecord.objects.update(recorded_on=TODAY() - timedelta(days=40))
    set_item_cost(InventoryItem.objects.get(pk=shop.rice.pk), D("120"))
    report = _get(shop, "/reports/food-cost/")
    meal = _dish(report, "Meals")
    assert (meal["cost"], meal["earlier_cost"], meal["rise_pct"]) == (60, 30, 100)
    assert set(meal["flags"]) == {"over_target", "low_margin", "cost_rise"}
    assert meal["actual_pct"] == 30, "a later price does not rewrite old sales"
    history = _get(shop, f"/reports/food-cost/dishes/{shop.meal.id}/")["history"]
    assert [row["cost"] for row in history] == [30, 60]
    assert record_costs(shop.restaurant) == 0, "nothing changed since"


def test_targets_can_be_set_for_a_dish_a_category_or_the_shop(shop):
    category = MenuCategory.objects.create(restaurant=shop.restaurant, name="Mains")
    shop.meal.category = category
    shop.meal.save()

    def patch(path, body, api=None):
        return (api or shop.api).patch(f"{API}/reports/food-cost/{path}", body, format="json").status_code

    def target():
        return _dish(_get(shop, "/reports/food-cost/"), "Meals")["target_pct"]

    assert target() == 35
    assert patch("limits/", {"target_food_cost_pct": "28"}) == 200 and target() == 28
    assert patch(f"categories/{category.id}/", {"target_food_cost_pct": "40"}) == 200 and target() == 40
    assert patch(f"dishes/{shop.meal.id}/", {"target_food_cost_pct": "25"}) == 200 and target() == 25
    assert patch(f"dishes/{shop.meal.id}/", {"target_food_cost_pct": None}) == 200 and target() == 40
    assert patch("limits/", {"min_margin_pct": "101"}) == 400
    assert patch("limits/", {"min_margin_pct": "1"}, _as(shop, "cashier")) == 403
    assert patch(f"dishes/{_setup('Reports Two').meal.id}/", {"target_food_cost_pct": "5"}) == 404


def test_prices_with_gst_inside_are_compared_without_it(shop):
    _settings(shop, tax_inclusive=True)
    shop.meal.price = 105
    shop.meal.save()
    assert _dish(_get(shop, "/reports/food-cost/"), "Meals")["price"] == 100


def test_stock_staff_and_production_reports(shop):
    _busy_day(shop)
    stock = _get(shop, "/reports/stock/")
    rice = InventoryItem.objects.get(pk=shop.rice.pk)
    assert stock["value"] == rice.quantity * rice.cost
    assert stock["used"][0]["quantity"] == 2 and stock["used"][0]["value"] == 120, "the cancelled plate was put back"
    assert stock["waste"]["total_value"] == 60
    staff = _get(shop, "/reports/staff/")
    assert staff["pay_total"]["earned"] == 0
    assert _get(shop, "/reports/production/")["products"] == []


def test_who_can_see_what(shop):
    def code(role, path):
        return _as(shop, role).get(f"{API}/reports/{path}/").status_code

    assert code("cashier", "sales") == 403
    assert code("inventory", "stock") == 200 and code("inventory", "profit") == 403
    assert code("inventory", "food-cost") == 403 and code("accountant", "profit") == 200
    assert code("manager", "food-cost") == 200
    seen = _as(shop, "manager").get(f"{API}/reports/staff/").data
    assert "pay" not in seen, "a manager cannot open payroll, so pay is left out"


def test_periods():
    assert previous(date(2026, 3, 1), date(2026, 3, 31)) == (date(2026, 2, 1), date(2026, 2, 28))
    assert previous(date(2026, 3, 10), date(2026, 3, 12)) == (date(2026, 3, 7), date(2026, 3, 9))
    assert buckets(date(2026, 1, 15), date(2026, 3, 2), "month") == [date(2026, m, 1) for m in (1, 2, 3)]
    assert len(buckets(date(2024, 1, 5), date(2026, 3, 2), "year")) == 3


@pytest.mark.parametrize("by", ["day", "month", "year"])
def test_any_step_gives_the_same_total(shop, by):
    _busy_day(shop)
    Order.objects.filter(total=105).update(placed_at=timezone.now() - timedelta(days=35))
    span = f"?from={TODAY() - timedelta(days=60)}&to={TODAY()}&by={by}"
    for path in ("sales", "profit"):
        report = _get(shop, f"/reports/{path}/{span}")
        whole = report["total"]["sales"] if path == "sales" else report["sales"]
        assert sum(row["sales"] for row in report["trend"]) == whole
    _get(shop, f"/reports/food-cost/{span}"), _get(shop, f"/reports/expenses/{span}")


def test_reports_do_not_query_per_dish(shop, django_assert_max_num_queries):
    from apps.menu.models import MenuItem

    for n in range(25):
        MenuItem.objects.create(restaurant=shop.restaurant, name=f"Dish {n}", price=50, recipe=shop.meal.recipe)
    _get(shop, "/reports/food-cost/")
    for path in ("food-cost", "profit", "sales", "stock", "staff", "expenses", "production"):
        with django_assert_max_num_queries(38):
            _get(shop, f"/reports/{path}/")
