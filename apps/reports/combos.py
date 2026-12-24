"""How combos sell, from finished bills. Cancelled bills are left out and money given back lowers the sales."""

from decimal import Decimal

from django.db.models import Count, DecimalField, F, Q, Sum
from django.db.models.functions import Coalesce

from apps.orders.models import Order
from apps.reports.dish_profit import profit_by, sold_lines
from apps.reports.periods import as_day, bucket_of, buckets, choose_step, previous

ZERO = Decimal("0")
_COMBO = ~Q(components=[])


_rate = DecimalField(max_digits=18, decimal_places=10)
_money = DecimalField(max_digits=18, decimal_places=6)


def finished_lines(restaurant, start, end):
    """Lines of bills that were paid, put on account or completed. A bill refunded in full sold nothing."""
    Pay = Order.PaymentStatus
    done = Q(order__payment_status=Pay.PAID) | Q(order__on_credit=True) | Q(order__status=Order.Status.COMPLETED)
    lines = sold_lines(restaurant, start, end).filter(done).exclude(order__payment_status=Pay.REFUNDED)
    # What was given back belongs to the whole bill, so each line loses the same share of it.
    kept = 1 - Coalesce(F("order__returned_amount") / F("order__total"), ZERO, output_field=_rate)
    return lines.filter(order__total__gt=0).annotate(kept_net=F("net") * kept)


_FIGURES = {
    "combos_sold": Coalesce(Sum("quantity", filter=_COMBO), ZERO, output_field=_money),
    "combo_sales": Coalesce(Sum("kept_net", filter=_COMBO, output_field=_money), ZERO, output_field=_money),
    "combo_orders": Count("order", filter=_COMBO, distinct=True),
    "item_sales": Coalesce(Sum("kept_net", filter=~_COMBO, output_field=_money), ZERO, output_field=_money),
    "items_sold": Coalesce(Sum("quantity", filter=~_COMBO), ZERO, output_field=_money),
    "orders": Count("order", distinct=True),
}


def _tidy(row) -> dict:
    row = {name: round(value, 2) if isinstance(value, Decimal) else value for name, value in row.items()}
    whole = row["combo_sales"] + row["item_sales"]
    row["combo_share"] = round(row["combo_sales"] * 100 / whole, 1) if whole else ZERO
    return row


def _saved(lines) -> Decimal:
    """What guests saved against buying the dishes one by one."""
    saved = ZERO
    for parts, quantity, price in lines.filter(_COMBO).values_list("components", "quantity", "unit_price"):
        if all("price" in part for part in parts):
            apart = sum((Decimal(part["price"]) * Decimal(part["quantity"]) for part in parts), ZERO)
            saved += max(apart - price, ZERO) * quantity
    return round(saved, 2)


def combo_report(restaurant, *, start, end, by="") -> dict:
    step = choose_step(start, end, by)
    lines = finished_lines(restaurant, start, end).order_by()
    found = {
        as_day(row.pop("bucket")): _tidy(row)
        for row in lines.values(bucket=bucket_of("order__placed_at", step)).annotate(**_FIGURES)
    }
    nothing = _tidy({name: 0 if name in ("orders", "combo_orders") else ZERO for name in _FIGURES})
    combos = [
        {
            **row,
            "sold": round(row["sold"], 3),
            "sales": round(row["sales"], 2),
            "saved": _saved(lines.filter(menu_item=row["menu_item"], name=row["name"])),
        }
        for row in lines.filter(_COMBO)
        .values("menu_item", "name")
        .annotate(orders=Count("order", distinct=True), sold=Sum("quantity"), sales=Sum("kept_net", output_field=_money))
    ]
    costs = {
        (row["menu_item"], row["name"]): (row["profit"], row["food_cost_pct"])
        for row in profit_by(finished_lines(restaurant, start, end).filter(_COMBO), "menu_item", "name")
    }
    for row in combos:
        row["profit"], row["food_cost_pct"] = costs.get((row["menu_item"], row["name"]), (None, None))
    return {
        "from": start,
        "to": end,
        "by": step,
        "total": {**_tidy(lines.aggregate(**_FIGURES)), "saved": _saved(lines)},
        "previous": _tidy(finished_lines(restaurant, *previous(start, end)).order_by().aggregate(**_FIGURES)),
        "trend": [{"date": day, **found.get(day, nothing)} for day in buckets(start, end, step)],
        "combos": sorted(combos, key=lambda row: (-row["sold"], -row["sales"], row["name"])),
    }
