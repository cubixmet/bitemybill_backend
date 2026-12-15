"""Food cost of every dish against its target.

"Now" is today's price and today's ingredient cost. "Actual" is what was saved with each
sale. A cost that is not known is shown as missing and is never counted as zero.
"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import F, Max
from django.utils import timezone

from apps.inventory.units import UnitBook
from apps.menu.costing import dish_cost, with_stock_links
from apps.menu.models import DishCostRecord, MenuItem
from apps.orders.tax import dish_rate
from apps.reports.dish_profit import profit_by, sold_lines
from apps.reports.periods import as_day, bucket_of, buckets, choose_step

HUNDRED = Decimal("100")
RISE_DAYS = 30


def limits(restaurant) -> dict:
    settings = restaurant.settings
    return {
        "target_food_cost_pct": settings.target_food_cost_pct,
        "min_margin_pct": settings.min_margin_pct,
        "cost_rise_alert_pct": settings.cost_rise_alert_pct,
        "waste_alert_pct": settings.waste_alert_pct,
    }


def price_before_tax(dish, restaurant) -> Decimal:
    rate = dish_rate(dish, restaurant) if restaurant.settings.tax_inclusive else 0
    return dish.price * HUNDRED / (HUNDRED + rate)


def _earlier_costs(restaurant, today) -> dict:
    """The cost each dish had 30 days ago, or at its first record since then."""
    rows = DishCostRecord.objects.filter(restaurant=restaurant, cost__isnull=False).order_by("recorded_on")
    before = {}
    for pk, day, cost in rows.values_list("menu_item_id", "recorded_on", "cost"):
        if day <= today - timedelta(days=RISE_DAYS) or pk not in before:
            before[pk] = cost
    return before


def dishes_now(restaurant, today=None) -> list[dict]:
    today = today or timezone.localdate()
    limit, earlier, book = limits(restaurant), _earlier_costs(restaurant, today), UnitBook()
    dishes = with_stock_links(
        MenuItem.objects.filter(restaurant=restaurant, deleted_at__isnull=True).select_related("category")
    )
    rows = []
    for dish in dishes:
        cost = dish_cost(dish, book)
        price = price_before_tax(dish, restaurant)
        category = dish.category
        target = next(
            value
            for value in (
                dish.target_food_cost_pct,
                category.target_food_cost_pct if category else None,
                limit["target_food_cost_pct"],
            )
            if value is not None
        )
        pct = None if cost.amount is None or not price else cost.amount / price * HUNDRED
        was = earlier.get(dish.pk)
        rise = (cost.amount - was) / was * HUNDRED if was and cost.amount is not None else None
        flags = []
        if cost.amount is None:
            flags.append("missing")
        if pct is not None and pct > target:
            flags.append("over_target")
        if pct is not None and HUNDRED - pct < limit["min_margin_pct"]:
            flags.append("low_margin")
        if rise is not None and limit["cost_rise_alert_pct"] and rise >= limit["cost_rise_alert_pct"]:
            flags.append("cost_rise")
        rows.append(
            {
                "menu_item": str(dish.pk),
                "name": dish.name,
                "category": category.name if category else "No category",
                "price": price.quantize(Decimal("0.01")),
                "cost": cost.amount,
                "source": cost.source,
                "food_cost_pct": None if pct is None else round(pct, 1),
                "margin_pct": None if pct is None else round(HUNDRED - pct, 1),
                "target_pct": target,
                "own_target": dish.target_food_cost_pct,
                "earlier_cost": was,
                "rise_pct": None if rise is None else round(rise, 1),
                "flags": flags,
            }
        )
    return rows


def record_costs(restaurant, today=None, rows=None) -> int:
    """Keep today's cost of each dish whose cost or price changed. Runs daily, and is safe to repeat."""
    today = today or timezone.localdate()
    rows = dishes_now(restaurant, today) if rows is None else rows
    records = DishCostRecord.objects.filter(restaurant=restaurant)
    newest = records.values("menu_item").annotate(day=Max("recorded_on")).values_list("menu_item", "day")
    days = dict(newest)
    last = {
        pk: (cost, price)
        for pk, day, cost, price in records.filter(recorded_on__in=set(days.values())).values_list(
            "menu_item_id", "recorded_on", "cost", "price"
        )
        if days[pk] == day
    }
    prices = dict(MenuItem.objects.filter(restaurant=restaurant).values_list("pk", "price"))
    changed = []
    for row in rows:
        dish = MenuItem._meta.pk.to_python(row["menu_item"])
        if dish not in last or last[dish] != (row["cost"], prices[dish]):
            changed.append(
                DishCostRecord(
                    restaurant=restaurant, menu_item_id=dish, recorded_on=today, cost=row["cost"], price=prices[dish]
                )
            )
    DishCostRecord.objects.bulk_create(
        changed, update_conflicts=True, unique_fields=["menu_item", "recorded_on"], update_fields=["cost", "price"]
    )
    return len(changed)


def food_cost_report(restaurant, *, start, end, by="") -> dict:
    step = choose_step(start, end, by)
    now = dishes_now(restaurant)
    record_costs(restaurant, rows=now)
    lines = sold_lines(restaurant, start, end)
    sold = {str(row["menu_item"]): row for row in profit_by(lines.filter(menu_item__isnull=False), "menu_item")}
    for row in now:
        actual = sold.get(row["menu_item"], {})
        row.update(
            sold=actual.get("sold", 0),
            sales=actual.get("sales", 0),
            actual_cost=actual.get("food_cost"),
            actual_pct=actual.get("food_cost_pct"),
            sales_without_cost=actual.get("sales_without_cost", 0),
        )
    by_category = profit_by(lines, "menu_item__category__name")
    for row in by_category:
        row["name"] = row.pop("menu_item__category__name") or "No category"
    found = {as_day(row.pop("bucket")): row for row in profit_by(lines, bucket=bucket_of("order__placed_at", step))}
    total = next(iter(profit_by(lines, shop=F("order__restaurant"))), None)
    return {
        "from": start,
        "to": end,
        "by": step,
        "limits": limits(restaurant),
        "total": total and {name: value for name, value in total.items() if name != "shop"},
        "dishes": sorted(now, key=lambda row: (row["food_cost_pct"] is None, -(row["food_cost_pct"] or 0), row["name"])),
        "categories": sorted(by_category, key=lambda row: -row["sales"]),
        "trend": [
            {"date": day, "sales": 0, "food_cost": None, "food_cost_pct": None, **found.get(day, {})}
            for day in buckets(start, end, step)
        ],
        "counts": {
            flag: sum(flag in row["flags"] for row in now)
            for flag in ("over_target", "low_margin", "cost_rise", "missing")
        },
    }


def cost_history(dish) -> list[dict]:
    return list(dish.cost_records.values("recorded_on", "cost", "price"))
