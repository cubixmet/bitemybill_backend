"""What was sold, worked out from the bills."""

from decimal import Decimal

from django.db.models import Case, Count, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce, ExtractHour, Round

from apps.meal_plans.services import METHOD
from apps.orders.models import Order, OrderPayment
from apps.reports.dish_profit import profit_by, sold_lines
from apps.reports.periods import as_day, bucket_of, buckets, choose_step, previous

_money = DecimalField(max_digits=18, decimal_places=2)
ZERO = Decimal("0")
# The same rounding as the books, so a sales report and the profit report agree.
_returned_tax = Case(
    When(total__gt=0, then=Round(F("tax") * F("returned_amount") / F("total"), 2)), default=Value(ZERO), output_field=_money
)


def _sum(expression, **extra):
    return Coalesce(Sum(expression, output_field=_money, **extra), Value(ZERO), output_field=_money)


def bills(restaurant, start, end):
    return (
        Order.objects.filter(restaurant=restaurant, placed_at__date__range=(start, end))
        .exclude(status=Order.Status.CANCELLED)
        .order_by()
    )


_FIGURES = {
    "orders": Count("id"),
    # Sales without GST, after discounts and returns. This is the figure in the profit report.
    "sales": _sum(F("total") - F("tax") - F("returned_amount") + _returned_tax),
    "billed": _sum(F("total") - F("returned_amount")),
}


def bill_totals(restaurant, start, end) -> dict:
    row = bills(restaurant, start, end).aggregate(
        **_FIGURES,
        discount=_sum("discount"),
        fees=_sum(F("delivery_fee") + F("packaging_fee")),
        tax=_sum(F("tax") - _returned_tax),
        returned=_sum("returned_amount"),
        unpaid=_sum(F("total") - F("returned_amount") - F("amount_paid"), filter=Q(on_credit=False)),
        on_credit=_sum(F("total") - F("returned_amount") - F("amount_paid"), filter=Q(on_credit=True)),
    )
    used = _by_method(restaurant, start, end).get(METHOD, ZERO)
    return {
        **row,
        "by_subscription": used,
        "average": round(row["billed"] / row["orders"], 2) if row["orders"] else ZERO,
    }


def _by_method(restaurant, start, end) -> dict:
    """How the bills of this period were paid, less refunds."""
    rows = (
        OrderPayment.objects.filter(order__in=bills(restaurant, start, end).values("pk"))
        .order_by()
        .values("method", "kind")
        .annotate(amount=Sum("amount"))
    )
    methods = {}
    for row in rows:
        sign = -1 if row["kind"] == OrderPayment.Kind.REFUND else 1
        methods[row["method"]] = methods.get(row["method"], ZERO) + sign * row["amount"]
    return methods


def sales_report(restaurant, *, start, end, by="") -> dict:
    step = choose_step(start, end, by)
    rows, lines = bills(restaurant, start, end), sold_lines(restaurant, start, end)
    found = {
        as_day(row.pop("bucket")): row
        for row in rows.values(bucket=bucket_of("placed_at", step)).annotate(**_FIGURES)
    }
    hours = {row["hour"]: row for row in rows.values(hour=ExtractHour("placed_at")).annotate(**_FIGURES)}
    items = profit_by(lines, "menu_item", "name")
    categories = profit_by(lines, "menu_item__category__name")
    for row in categories:
        row["name"] = row.pop("menu_item__category__name") or "No category"
    cancelled = Order.objects.filter(
        restaurant=restaurant, placed_at__date__range=(start, end), status=Order.Status.CANCELLED
    ).aggregate(orders=Count("id"), billed=_sum("total"))
    return {
        "from": start,
        "to": end,
        "by": step,
        "total": bill_totals(restaurant, start, end),
        "previous": bill_totals(restaurant, *previous(start, end)),
        "cancelled": cancelled,
        "trend": [
            {"date": day, "orders": 0, "sales": ZERO, "billed": ZERO, **found.get(day, {})}
            for day in buckets(start, end, step)
        ],
        "hours": [hours[hour] for hour in sorted(hours)],
        "order_types": list(rows.values("order_type").annotate(**_FIGURES).order_by("-billed")),
        "channels": list(rows.values("channel").annotate(**_FIGURES).order_by("-billed")),
        "items": sorted(items, key=lambda row: -row["sales"]),
        "categories": sorted(categories, key=lambda row: -row["sales"]),
        "payments": [
            {"method": method, "amount": amount}
            for method, amount in sorted(_by_method(restaurant, start, end).items(), key=lambda row: -row[1])
        ],
    }
