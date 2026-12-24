"""The daily check: make what is due today, then tell people what needs attention.

Each subject gives at most one alert a day, with a total. A record is mentioned a few days before
its day, on the day, the day after, and then once a week, so nobody learns to ignore the alerts.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from apps.customers.credit import issue_monthly_statements, statement_status, unpaid_orders
from apps.customers.models import CustomerStatement
from apps.expenses.bills import make_upcoming
from apps.expenses.models import Bill
from apps.inventory.models import InventoryItem, InventoryLedger, PurchaseOrder
from apps.inventory.waste_report import waste_report
from apps.meal_plans.models import MealSubscription
from apps.menu.models import DishCostRecord
from apps.notifications.services import notify
from apps.reports.food_cost import dishes_now, record_costs
from apps.restaurants.models import Restaurant
from apps.staff.models import DailyWageSettlement, PayrollRun, StaffProfile
from apps.todos.models import Todo
from apps.todos.routines import make_due

log = logging.getLogger(__name__)
ZERO = Decimal("0")


def rupees(amount) -> str:
    return f"₹{amount:,.2f}".removesuffix(".00")


def worth_saying(day, today, *, before=3) -> bool:
    left = (day - today).days
    return left in (before, 0, -1) or (left < 0 and left % 7 == 0)


def names(rows, limit=3) -> str:
    rows = list(rows)
    more = len(rows) - limit
    return ", ".join(rows[:limit]) + (f" and {more} more" if more > 0 else "")


def count(number, one, many) -> str:
    return f"{number} {one if number == 1 else many}"


def _due_alert(restaurant, kind, today, rows, *, one, many):
    """`rows` are (who, amount or None, due day, days before). Says something only when one of them is worth it."""
    if not any(worth_saying(day, today, before=before) for _, _, day, before in rows):
        return
    late = [row for row in rows if row[2] < today]
    now = [row for row in rows if row[2] == today]
    soon = [row for row in rows if row[2] > today]

    def part(group, words):
        if not group:
            return ""
        total = sum((row[1] or ZERO for row in group), ZERO)
        unknown = " (some have no amount yet)" if any(row[1] is None for row in group) else ""
        return f"{words}: {names(row[0] for row in group)} · {rupees(total)}{unknown}."

    title = f"{count(len(late or now or soon), one, many)} {'overdue' if late else 'due today' if now else 'coming up'}"
    body = " ".join(filter(None, [part(late, "Overdue"), part(now, "Today"), part(soon, "Soon")]))
    notify(restaurant, kind, title, body, key=f"{kind}:{today}")


def bills_to_pay(restaurant, today):
    make_upcoming(restaurant, today)
    bills = Bill.objects.filter(
        restaurant=restaurant, cancelled_at=None, due_date__lte=today + timedelta(days=35)
    ).select_related("recurring")
    rows = []
    for bill in bills:
        before = bill.recurring.remind_days if bill.recurring else 3
        # A bill that nobody confirmed is not owed yet, but it still needs a look.
        if (bill.balance > 0 or not bill.confirmed_at) and bill.due_date <= today + timedelta(days=before):
            rows.append((bill.payee, bill.amount if not bill.confirmed_at else bill.balance, bill.due_date, before))
    _due_alert(restaurant, "payables", today, rows, one="bill", many="bills")


def suppliers_to_pay(restaurant, today):
    Status = PurchaseOrder.Status
    orders = PurchaseOrder.objects.filter(
        restaurant=restaurant, status__in=(Status.RECEIVED, Status.PAID), due_date__lte=today + timedelta(days=3)
    ).select_related("supplier")
    rows = [(po.supplier.name, po.pending_amount, po.due_date, 3) for po in orders if po.pending_amount > 0]
    _due_alert(restaurant, "supplier_due", today, rows, one="supplier payment", many="supplier payments")


def customers_to_pay(restaurant, today):
    issue_monthly_statements(restaurant, today)
    # An older statement is carried into the newest one, so only the newest counts.
    newest = (
        CustomerStatement.objects.filter(restaurant=restaurant, due_on__lte=today)
        .select_related("customer")
        .order_by("customer", "-period_end")
        .distinct("customer")
    )
    rows = []
    for issued in newest:
        left = statement_status(issued)["left"]
        if left > 0:
            rows.append((issued.customer.name, left, issued.due_on, 0))
    # Customers without a monthly statement have some days to pay each bill.
    bills = unpaid_orders(
        restaurant=restaurant, on_credit=True, customer__isnull=False, customer__monthly_statement=False
    ).select_related("customer")
    owing = {}
    for bill in bills.order_by("placed_at"):
        due = timezone.localdate(bill.placed_at) + timedelta(days=bill.customer.credit_days)
        if due <= today:
            oldest, total = owing.get(bill.customer, (due, ZERO))
            owing[bill.customer] = (oldest, total + bill.owed)
    rows += [(customer.name, total, due, 0) for customer, (due, total) in owing.items()]
    _due_alert(restaurant, "customer_credit", today, rows, one="customer account", many="customer accounts")


def food_about_to_expire(restaurant, today):
    items = InventoryItem.objects.filter(
        restaurant=restaurant, quantity__gt=0, expiry__lte=today + timedelta(days=3)
    ).order_by("expiry")
    items = list(items)
    if not any(worth_saying(item.expiry, today) for item in items):
        return
    past = [item.name for item in items if item.expiry < today]
    soon = [item.name for item in items if item.expiry >= today]
    if past:
        title = count(len(past), "item is past its date", "items are past their date")
    else:
        title = count(len(soon), "item expires soon", "items expire soon")
    body = " ".join(
        filter(None, [f"Past the date: {names(past)}." if past else "", f"Use first: {names(soon)}." if soon else ""])
    )
    notify(restaurant, "expiry", title, body, key=f"expiry:{today}")


def waste_this_week(restaurant, today):
    """On Mondays, last week's waste against the food sold in the same days."""
    if today.weekday() != 0:
        return
    limit = restaurant.settings.waste_alert_pct
    if not limit:
        return
    start, end = today - timedelta(days=7), today - timedelta(days=1)
    waste = waste_report(restaurant, date_from=start, date_to=end)
    Type = InventoryLedger.Type
    moved = InventoryLedger.objects.filter(restaurant=restaurant, occurred_on__range=(start, end)).aggregate(
        sold=Sum("amount", filter=Q(entry_type=Type.SALES_CONSUMPTION)),
        back=Sum("amount", filter=Q(entry_type=Type.SALE_CANCELLED)),
    )
    lost, used = waste["loss_value"], (moved["sold"] or ZERO) - (moved["back"] or ZERO)
    if lost <= 0 or lost * 100 < limit * (lost + used):
        return
    share = lost * 100 / (lost + used)
    worst = names(row["name"] for row in waste["by_item"] if row["value"] > 0)
    body = f"{share:.0f}% of the food that left your stock was wasted. Your limit is {limit:.0f}%. Most of it: {worst}."
    notify(restaurant, "wastage", f"{rupees(lost)} of food wasted last week", body, key=f"wastage:{today}")


def food_cost(restaurant, today):
    """Dishes that became too expensive to make today, not the ones already known."""
    rows = dishes_now(restaurant, today)
    record_costs(restaurant, today, rows)
    changed = {
        str(pk)
        for pk in DishCostRecord.objects.filter(restaurant=restaurant, recorded_on=today).values_list("menu_item", flat=True)
    }
    # The first record of a dish is only a starting point. It did not get worse today.
    known = {
        str(pk)
        for pk in DishCostRecord.objects.filter(restaurant=restaurant, recorded_on__lt=today)
        .values_list("menu_item", flat=True)
        .distinct()
    }
    bad = [
        row
        for row in rows
        if row["menu_item"] in changed & known and {"over_target", "cost_rise"} & set(row["flags"])
    ]
    if bad:
        body = ". ".join(
            f"{row['name']} costs {rupees(row['cost'])} to make, {row['food_cost_pct']}% of its price" for row in bad[:3]
        )
        more = f" and {len(bad) - 3} more" if len(bad) > 3 else ""
        title = f"{len(bad)} {'dish is' if len(bad) == 1 else 'dishes are'} over the food cost you set"
        notify(restaurant, "food_cost", title, f"{body}{more}.", key=f"food_cost:{today}")


def meal_plans_ending(restaurant, today):
    plans = MealSubscription.objects.filter(
        restaurant=restaurant, closed_at=None, renewed_as=None, end_on__range=(today, today + timedelta(days=3))
    )
    ending = []
    for plan in plans.select_related("customer__user").prefetch_related("pauses"):
        if plan.status not in ("active", "paused") or (plan.end_on - today).days not in (3, 0):
            continue
        ending.append(plan.customer.name)
        if plan.customer.user:
            when = "today" if plan.end_on == today else f"on {plan.end_on:%d %b}"
            notify(
                restaurant,
                "plan_ending",
                f"Your {plan.plan_name} ends {when}",
                f"Ask {restaurant.name} to renew it.",
                user=plan.customer.user,
                key=f"plan:{plan.pk}:{plan.end_on}:{today}",
            )
    if ending:
        title = f"{len(ending)} meal {'plan ends' if len(ending) == 1 else 'plans end'} in the next 3 days"
        notify(restaurant, "subscription_ending", title, f"{names(ending)}. Ask if they want to renew.", key=f"plans:{today}")


def salaries(restaurant, today):
    """On the 1st and the 7th, if last month is not finished. On Mondays, for daily wages left unpaid."""
    if today.day in (1, 7):
        month = f"{today.replace(day=1) - timedelta(days=1):%Y-%m}"
        run = PayrollRun.objects.filter(restaurant=restaurant, period=month).first()
        staff = StaffProfile.objects.filter(restaurant=restaurant, is_active=True, wage_type="monthly")
        if run is None and staff.exists():
            notify(restaurant, "payroll_due", f"Salaries for {month} are not made yet", "Open Payroll and check them.", key=f"payroll:{today}")
        elif run and run.status == PayrollRun.Status.DRAFT:
            notify(restaurant, "payroll_due", f"Salaries for {month} wait for approval", f"Total {rupees(run.total)}.", key=f"payroll:{today}")
        elif run and run.pending_amount > 0:
            notify(restaurant, "payroll_due", f"Salaries for {month} are not fully paid", f"{rupees(run.pending_amount)} left to pay.", key=f"payroll:{today}")
    if today.weekday() == 0:
        wages = DailyWageSettlement.objects.filter(restaurant=restaurant, approved=True)
        left = sum((wage.pending_amount for wage in wages), ZERO)
        if left > 0:
            notify(restaurant, "payroll_due", "Daily wages are waiting", f"{rupees(left)} left to pay.", key=f"wages:{today}")


def routine_work(restaurant, today):
    """Yesterday's routine tasks that nobody marked as done."""
    make_due(restaurant, today)
    missed = Todo.objects.filter(
        restaurant=restaurant, routine_day=today - timedelta(days=1), status=Todo.Status.OPEN
    ).order_by("due_at")
    titles = [task.title for task in missed]
    if titles:
        title = f"{count(len(titles), 'routine task was', 'routine tasks were')} not done yesterday"
        notify(restaurant, "tasks_missed", title, f"{names(titles)}.", key=f"routines:{today}")


CHECKS = (
    routine_work,
    bills_to_pay,
    suppliers_to_pay,
    customers_to_pay,
    food_about_to_expire,
    waste_this_week,
    food_cost,
    meal_plans_ending,
    salaries,
)


def check_restaurant(restaurant, today=None) -> list[str]:
    """Run every check. One that fails must not stop the others. Returns the names of those that failed."""
    today = today or timezone.localdate()
    failed = []
    for check in CHECKS:
        try:
            check(restaurant, today)
        except Exception:
            log.exception("Daily check %s failed for restaurant %s", check.__name__, restaurant.pk)
            failed.append(check.__name__)
    return failed


def check_all(today=None) -> dict:
    """Safe to run more than once a day."""
    restaurants = Restaurant.objects.filter(is_archived=False).select_related("settings")
    return {r.name: failed for r in restaurants if (failed := check_restaurant(r, today))}
