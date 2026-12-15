"""Stock, production, staff and expense reports, each from its own module's records."""

from decimal import Decimal

from django.db.models import Case, Count, DecimalField, F, Q, Sum, When
from django.utils import timezone

from apps.expenses.models import Bill, Expense
from apps.inventory.models import InventoryItem, InventoryLedger, PurchaseOrder, StockReturn
from apps.inventory.waste_report import waste_report
from apps.production.models import ProductionBatch
from apps.reports.periods import buckets, choose_step, first_day
from apps.staff.advances import advances_owed
from apps.staff.models import Attendance, DailyWageSettlement, PayrollRun, Payslip

ZERO = Decimal("0")
_money = DecimalField(max_digits=18, decimal_places=2)
_Type = InventoryLedger.Type


def _total(queryset, expression) -> Decimal:
    return (queryset.aggregate(s=Sum(expression, output_field=_money))["s"] or ZERO).quantize(Decimal("0.01"))


def stock_report(restaurant, *, start, end) -> dict:
    items = InventoryItem.objects.filter(restaurant=restaurant, deleted_at__isnull=True)
    ledger = InventoryLedger.objects.filter(restaurant=restaurant, occurred_on__range=(start, end)).order_by()
    # Going out is negative. A cancelled sale puts its stock back.
    value = Sum(Case(When(quantity__lt=0, then=F("amount")), default=-F("amount")), output_field=_money)

    def moved(*kinds):
        rows = (
            ledger.filter(entry_type__in=kinds)
            .values("item", "item__name", "item__unit__code")
            .annotate(value=value, moved=-Sum("quantity"), missing=Count("id", filter=Q(amount__isnull=True)))
            .order_by("-value", "item__name")
        )
        return [
            {
                "item": str(row["item"]),
                "name": row["item__name"],
                "unit": row["item__unit__code"],
                "quantity": row["moved"],
                "value": row["value"],
                "missing_cost": row["missing"] > 0,
            }
            for row in rows
        ]

    bought = PurchaseOrder.objects.filter(
        restaurant=restaurant,
        created_at__date__range=(start, end),
        status__in=[PurchaseOrder.Status.RECEIVED, PurchaseOrder.Status.PAID],
    ).order_by()
    returns = StockReturn.objects.filter(restaurant=restaurant, created_at__date__range=(start, end))
    waste = waste_report(restaurant, date_from=start, date_to=end)
    return {
        "from": start,
        "to": end,
        # Stock is always as of now. The rest is for the period.
        "value": _total(items, F("quantity") * F("cost")),
        "without_cost": items.filter(cost=0, quantity__gt=0).count(),
        "value_by_category": [
            {"name": row["category"] or "General", "value": row["value"], "items": row["n"]}
            for row in items.values("category")
            .annotate(value=Sum(F("quantity") * F("cost"), output_field=_money), n=Count("id"))
            .order_by("-value")
        ],
        "used": moved(_Type.SALES_CONSUMPTION, _Type.SALE_CANCELLED, _Type.PRODUCTION_CONSUMPTION),
        "suppliers": list(
            bought.values(name=F("supplier__name"))
            .annotate(bills=Count("id"), owed=Sum(F("total") - F("returned_amount") - F("amount_paid")), billed=Sum("total"))
            .order_by("-billed")
        ),
        "bought": _total(bought, "total"),
        "waste": {"total_value": waste["total_value"], "by_item": waste["by_item"][:20], "by_reason": waste["by_reason"]},
        "returns": [
            {
                "item": row.item.name,
                "supplier": row.supplier.name if row.supplier else "",
                "quantity": row.quantity,
                "unit": row.item.unit.code,
                "value": row.value,
                "status": row.get_status_display(),
                "reason": row.reason,
            }
            for row in returns.select_related("item__unit", "supplier").order_by("-created_at")
        ],
        "low": [
            {"name": i.name, "quantity": i.quantity, "minimum": i.minimum, "unit": i.unit.code}
            for i in items.filter(quantity__lte=F("minimum")).select_related("unit").order_by("name")
        ],
    }


def production_report(restaurant, *, start, end) -> dict:
    batches = ProductionBatch.objects.filter(restaurant=restaurant, created_at__date__range=(start, end)).order_by()
    done = batches.filter(status=ProductionBatch.Status.COMPLETED)
    rows = [
        {
            "name": row["product_name"],
            "unit": row["unit"],
            "batches": row["n"],
            "planned": row["planned"],
            "made": row["made"],
            "wasted": row["wasted"],
            "yield_pct": round(row["made"] / row["planned"] * 100, 1) if row["planned"] else None,
        }
        for row in done.values("product_name", "unit")
        .annotate(n=Count("id"), planned=Sum("planned_qty"), made=Sum("actual_qty"), wasted=Sum("wastage_qty"))
        .order_by("product_name")
    ]
    used = InventoryLedger.objects.filter(
        restaurant=restaurant, entry_type=_Type.PRODUCTION_CONSUMPTION, occurred_on__range=(start, end)
    )
    return {
        "from": start,
        "to": end,
        "statuses": dict(batches.values_list("status").annotate(n=Count("id"))),
        "products": rows,
        "ingredients_value": _total(used, "amount"),
        "recent": list(
            batches.order_by("-created_at").values(
                "id", "product_name", "unit", "planned_qty", "actual_qty", "wastage_qty", "status", "staff_name", "created_at"
            )[:30]
        ),
    }


def staff_report(restaurant, *, start, end, with_pay: bool) -> dict:
    marks = Attendance.objects.filter(restaurant=restaurant, date__range=(start, end)).order_by()
    people = {}
    for row in marks.values("staff", "staff__name", "mark").annotate(n=Count("id")):
        person = people.setdefault(
            row["staff"], {"staff": str(row["staff"]), "name": row["staff__name"], **dict.fromkeys(Attendance.Mark.values, 0)}
        )
        person[row["mark"]] = row["n"]
    result = {
        "from": start,
        "to": end,
        "attendance": sorted(people.values(), key=lambda row: row["name"]),
        "by_date": [
            {"date": row["date"], "present": row["present"], "away": row["away"]}
            for row in marks.values("date")
            .annotate(
                present=Count("id", filter=Q(mark__in=["present", "late", "half_day"])),
                away=Count("id", filter=Q(mark__in=["absent", "leave"])),
            )
            .order_by("date")
        ],
    }
    if not with_pay:
        return result
    wages = DailyWageSettlement.objects.filter(restaurant=restaurant, approved=True, date__range=(start, end)).order_by()
    # Salaries belong to the day they were approved, as in the books.
    slips = (
        Payslip.objects.filter(run__restaurant=restaurant, run__approved_at__date__range=(start, end))
        .exclude(run__status=PayrollRun.Status.DRAFT)
        .order_by()
    )
    pay = {}
    for kind, rows in (
        ("wages", wages.values("staff__name").annotate(earned=Sum("amount"), paid=Sum("amount_paid"))),
        (
            "salary",
            slips.values("staff__name").annotate(
                earned=Sum(F("net") + Case(When(advance_tracked=True, then=F("advance")), default=0, output_field=_money)),
                paid=Sum(F("amount_paid") + Case(When(advance_tracked=True, then=F("advance")), default=0, output_field=_money)),
            ),
        ),
    ):
        for row in rows:
            person = pay.setdefault(row["staff__name"], {"name": row["staff__name"], "wages": ZERO, "salary": ZERO, "paid": ZERO})
            person[kind] += row["earned"]
            person["paid"] += row["paid"]
    for person in pay.values():
        person["earned"] = person["wages"] + person["salary"]
        person["left"] = person["earned"] - person["paid"]
    result["pay"] = sorted(pay.values(), key=lambda row: -row["earned"])
    result["pay_total"] = {name: sum((p[name] for p in pay.values()), ZERO) for name in ("wages", "salary", "earned", "paid", "left")}
    result["advances_out"] = sum(advances_owed(restaurant, drafts=False).values(), ZERO)
    return result


def expense_report(restaurant, *, start, end, by="") -> dict:
    """Expenses paid at once, and bills on the day they were billed, whether or not they are paid."""
    step = choose_step(start, end, by)
    sources = (
        (Expense.objects.filter(restaurant=restaurant, date__range=(start, end)), "date"),
        (
            Bill.objects.filter(
                restaurant=restaurant, bill_date__range=(start, end), confirmed_at__isnull=False, cancelled_at__isnull=True
            ),
            "bill_date",
        ),
    )
    categories, payees = {}, {}
    trend = dict.fromkeys(buckets(start, end, step), ZERO)
    for rows, day_field in sources:
        for row in (
            rows.order_by()
            .values("category__name", "category__parent__name", "payee", day=F(day_field))
            .annotate(amount=Sum("amount"), n=Count("id"))
        ):
            group = row["category__parent__name"] or row["category__name"]
            found = categories.setdefault(group, {"name": group, "amount": ZERO, "entries": 0, "parts": {}})
            found["amount"] += row["amount"]
            found["entries"] += row["n"]
            found["parts"][row["category__name"]] = found["parts"].get(row["category__name"], ZERO) + row["amount"]
            payees[row["payee"]] = payees.get(row["payee"], ZERO) + row["amount"]
            trend[first_day(row["day"], step)] += row["amount"]

    def largest(amounts):
        return [{"name": name, "amount": amount} for name, amount in sorted(amounts.items(), key=lambda row: -row[1])]

    unpaid = Bill.objects.filter(
        restaurant=restaurant, confirmed_at__isnull=False, cancelled_at__isnull=True, amount_paid__lt=F("amount")
    )
    return {
        "from": start,
        "to": end,
        "by": step,
        "total": sum(trend.values(), ZERO),
        "categories": [
            {**row, "parts": largest(row["parts"])} for row in sorted(categories.values(), key=lambda row: -row["amount"])
        ],
        "payees": largest(payees)[:15],
        "trend": [{"date": day, "amount": amount} for day, amount in trend.items()],
        "unpaid_bills": _total(unpaid, F("amount") - F("amount_paid")),
        "overdue_bills": _total(unpaid.filter(due_date__lt=timezone.localdate()), F("amount") - F("amount_paid")),
    }
