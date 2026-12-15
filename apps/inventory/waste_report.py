"""Wastage totals for a period, worked out from the stock ledger."""

from django.db.models import Case, Count, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce

from apps.inventory.models import InventoryLedger

# Wasted on this many different days in the period counts as a habit, not an accident.
FREQUENT_DAYS = 3

_money = DecimalField(max_digits=16, decimal_places=2)
# A cancelled order puts its preparation waste back, so a positive row lowers the total.
_value = Coalesce(
    Sum(Case(When(quantity__lt=0, then=F("amount")), default=-F("amount"), output_field=_money)), Value(0), output_field=_money
)


def waste_report(restaurant, *, date_from, date_to):
    rows = InventoryLedger.objects.filter(
        restaurant=restaurant,
        entry_type=InventoryLedger.Type.WASTE,
        occurred_on__range=(date_from, date_to),
    ).order_by()
    stats = {"value": _value, "entries": Count("id", filter=Q(quantity__lt=0))}

    def group(*fields):
        return rows.values(*fields).annotate(**stats)

    items = [
        {
            "item": str(row["item"]),
            "name": row["item__name"],
            "category": row["item__category"] or "General",
            "unit_code": row["item__unit__code"],
            "quantity": row["qty"],
            "value": row["value"],
            "entries": row["entries"],
            "days": row["days"],
            "missing_cost": row["missing"] > 0,
        }
        for row in group("item", "item__name", "item__category", "item__unit__code")
        .annotate(qty=-Sum("quantity"), days=Count("occurred_on", distinct=True), missing=Count("id", filter=Q(amount=None)))
        .order_by("-value", "item__name")
    ]
    reasons = dict(InventoryLedger.WasteReason.choices)
    kinds = {row["waste_kind"]: row["value"] for row in group("waste_kind")}
    return {
        "from": date_from,
        "to": date_to,
        "total_value": sum(kinds.values()),
        "process_value": kinds.get("process", 0),
        "loss_value": sum(value for kind, value in kinds.items() if kind != "process"),
        "entries": sum(item["entries"] for item in items),
        # The total leaves these out, because their cost was never entered.
        "missing_cost_items": [item["name"] for item in items if item["missing_cost"]],
        "by_item": items,
        "by_category": [
            {"name": row["item__category"] or "General", "value": row["value"], "entries": row["entries"]}
            for row in group("item__category").order_by("-value")
        ],
        "by_reason": [
            {
                "reason": row["waste_reason"],
                "name": reasons.get(row["waste_reason"], "Not given"),
                "value": row["value"],
                "entries": row["entries"],
            }
            for row in group("waste_reason").order_by("-value")
        ],
        "by_date": [
            {"date": row["occurred_on"], "value": row["value"], "entries": row["entries"]}
            for row in group("occurred_on").order_by("occurred_on")
        ],
        "by_person": [
            {"name": row["responsible"] or "Not given", "value": row["value"], "entries": row["entries"]}
            for row in group("responsible").order_by("-value")
        ],
        "frequent": [item for item in items if item["days"] >= FREQUENT_DAYS],
    }
