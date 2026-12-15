"""Sales, food cost and profit of each dish, from the costs saved when it was sold."""

from decimal import Decimal

from django.db.models import Count, DecimalField, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Round

from apps.orders.models import Order, OrderItem, OrderItemModifier

_money = DecimalField(max_digits=18, decimal_places=6)


def sold_lines(restaurant, date_from, date_to):
    """Every line sold, with `net`: its share of the bill after discount, without tax or delivery charges."""
    lines = OrderItem.objects.filter(
        order__restaurant=restaurant, order__placed_at__date__range=(date_from, date_to)
    ).exclude(order__status=Order.Status.CANCELLED)
    extras = OrderItemModifier.objects.filter(item=OuterRef("pk")).order_by().values("item").annotate(t=Sum("price"))
    return lines.filter(order__subtotal__gt=0).annotate(
        gross=(F("unit_price") + Coalesce(Subquery(extras.values("t")), Value(Decimal("0")), output_field=_money))
        * F("quantity"),
        net=F("gross")
        * (F("order__total") - F("order__tax") - F("order__delivery_fee") - F("order__packaging_fee"))
        / F("order__subtotal"),
    )


def profit_by(lines, *fields, **named):
    """Add the lines up by any field. Profit counts only the sales whose food cost was known."""
    rows = (
        lines.order_by()
        .values(*fields, **named)
        .annotate(
            sold=Sum("quantity"),
            discount=Sum("discount"),
            sales=Round(Sum("net", output_field=_money), 2),
            costed_sales=Round(Sum("net", filter=Q(food_cost__isnull=False), output_field=_money), 2),
            sales_without_cost=Count("id", filter=Q(food_cost__isnull=True)),
            # Last, because the name hides the column from whatever follows it.
            food_cost=Sum("food_cost"),
        )
    )
    result = []
    for row in rows:
        costed, cost = row.pop("costed_sales"), row["food_cost"]
        row["profit"] = None if cost is None else costed - cost
        row["food_cost_pct"] = round(cost / costed * 100, 1) if cost is not None and costed else None
        result.append(row)
    return result


def dish_profit(restaurant, *, date_from, date_to, combos_only=False):
    lines = sold_lines(restaurant, date_from, date_to)
    if combos_only:
        lines = lines.filter(menu_item__is_combo=True)
    rows = profit_by(lines, "menu_item", "menu_item__is_combo", "name")
    for row in rows:
        row["is_combo"] = bool(row.pop("menu_item__is_combo"))
    return sorted(rows, key=lambda row: (-row["sales"], row["name"]))
