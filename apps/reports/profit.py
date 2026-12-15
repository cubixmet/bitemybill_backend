"""Profit for any period, read from the books.

Gross profit is sales less the food used, wasted and lost. Operating profit also takes off
wages, rent and the other running costs. Net profit adds income that is not from sales.
"""

from decimal import Decimal

from django.db.models import F, Sum

from apps.accounting import books
from apps.accounting.cashbook import cashbook
from apps.accounting.models import Account, JournalEntry, JournalLine
from apps.accounting.services import _profit_steps, profit_and_loss
from apps.reports.dish_profit import profit_by, sold_lines
from apps.reports.periods import as_day, bucket_of, buckets, choose_step, first_day, previous
from apps.reports.sales import bill_totals

ZERO = Decimal("0")
STEPS = ("sales", "cost_of_sales", "gross_profit", "operating_expenses", "operating_profit", "other_income", "net_profit")


def margin(amount, sales):
    return round(amount / sales * 100, 1) if sales else None


def _with_margins(result) -> dict:
    return {
        **result,
        "gross_margin": margin(result["gross_profit"], result["sales"]),
        "operating_margin": margin(result["operating_profit"], result["sales"]),
        "net_margin": margin(result["net_profit"], result["sales"]),
    }


def profit_trend(restaurant, start, end, step) -> list[dict]:
    rows = (
        JournalLine.objects.filter(
            entry__restaurant=restaurant,
            entry__status=JournalEntry.Status.POSTED,
            entry__date__range=(start, end),
            account__account_type__in=[Account.Type.INCOME, Account.Type.EXPENSE],
        )
        .order_by()
        # A journal's date is already a plain day.
        .values("account__code", "account__account_type", day=F("entry__date") if step == "day" else bucket_of("entry__date", step))
        .annotate(net=Sum("credit") - Sum("debit"))
    )
    found = {day: ([], []) for day in buckets(start, end, step)}
    for row in rows:
        income = row["account__account_type"] == Account.Type.INCOME
        amount = row["net"] if income else -row["net"]
        found[first_day(as_day(row["day"]), step)][0 if income else 1].append(
            {"code": row["account__code"], "amount": amount}
        )
    trend = []
    for day, (income, expenses) in found.items():
        steps = _profit_steps(income, expenses)
        trend.append({"date": day, **steps, "net_profit": steps["operating_profit"] + steps["other_income"]})
    return trend


def _wages(report):
    return sum((row["amount"] for row in report["expenses"] if row["code"] == books.WAGES), ZERO)


def profit_report(restaurant, *, start, end, by="") -> dict:
    step = choose_step(start, end, by)
    result = profit_and_loss(restaurant, date_from=start, date_to=end)
    before = profit_and_loss(restaurant, date_from=previous(start, end)[0], date_to=previous(start, end)[1])
    lines = sold_lines(restaurant, start, end)
    categories = profit_by(lines, "menu_item__category__name")
    for row in categories:
        row["name"] = row.pop("menu_item__category__name") or "No category"
    dishes = profit_by(lines, "menu_item", "name")
    money = cashbook(restaurant, date_from=start, date_to=end, limit=1)
    bills = bill_totals(restaurant, start, end)
    started = books.started_at(restaurant)
    return {
        **_with_margins(result),
        "by": step,
        "books_started_at": started,
        "wages": _wages(result),
        "previous": {
            "from": previous(start, end)[0],
            "to": previous(start, end)[1],
            **{name: before[name] for name in STEPS},
        },
        "discounts": bills["discount"],
        "trend": profit_trend(restaurant, start, end, step),
        "categories": sorted(categories, key=lambda row: -row["sales"]),
        "dishes": sorted(dishes, key=lambda row: (row["profit"] is None, -(row["profit"] or 0))),
        # A sale is not the same as money in hand, so both are shown.
        "money": {
            "billed": bills["billed"],
            "put_on_credit": bills["on_credit"],
            "paid_by_subscription": bills["by_subscription"],
            "received": [row for row in money["by_category"] if row["received"]],
            "total_received": sum((row["received"] for row in money["by_category"]), ZERO),
        },
    }
