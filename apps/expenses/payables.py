"""What the shop must pay, gathered from bills, purchases and payroll."""

from decimal import Decimal

from django.utils import timezone

from apps.expenses.bills import make_upcoming
from apps.expenses.models import Bill

ZERO = Decimal("0")


def _sum(rows, name):
    return sum((getattr(row, name) or ZERO for row in rows), ZERO)


def payables_summary(restaurant, membership=None) -> dict:
    def may_see(scope):
        return membership is None or membership.has_permission(scope, "View")

    make_upcoming(restaurant)
    today = timezone.localdate()
    bills = list(Bill.objects.filter(restaurant=restaurant, cancelled_at__isnull=True))
    owed = [bill for bill in bills if bill.balance > 0]
    upcoming = [bill for bill in bills if not bill.confirmed_at]
    data = {
        "bills": {
            "owed": _sum(owed, "balance"),
            "overdue": _sum([bill for bill in owed if bill.due_date < today], "balance"),
            "count": len(owed),
        },
        "upcoming": {
            "amount": _sum(upcoming, "amount"),
            "count": len(upcoming),
            "without_amount": sum(1 for bill in upcoming if bill.amount is None),
            "to_confirm": sum(1 for bill in upcoming if bill.due_date <= today),
        },
    }
    if may_see("procurement"):
        from apps.inventory.models import PurchaseOrder

        status = PurchaseOrder.Status
        purchases = [
            po
            for po in PurchaseOrder.objects.filter(restaurant=restaurant, status__in=(status.RECEIVED, status.PAID))
            if po.pending_amount > 0
        ]
        data["suppliers"] = {
            "owed": _sum(purchases, "pending_amount"),
            "overdue": _sum([po for po in purchases if po.due_date and po.due_date < today], "pending_amount"),
            "count": len(purchases),
        }
    if may_see("payroll"):
        from apps.staff.models import DailyWageSettlement, PayrollRun

        wages = [w for w in DailyWageSettlement.objects.filter(restaurant=restaurant, approved=True) if w.pending_amount > 0]
        runs = [
            run
            for run in PayrollRun.objects.filter(restaurant=restaurant).exclude(status=PayrollRun.Status.DRAFT)
            if run.pending_amount > 0
        ]
        data["staff"] = {
            "owed": _sum(wages, "pending_amount") + _sum(runs, "pending_amount"),
            "overdue": ZERO,
            "count": len(wages) + len(runs),
        }
    groups = [data[name] for name in ("bills", "suppliers", "staff") if name in data]
    data["total"] = sum((group["owed"] for group in groups), ZERO)
    data["overdue"] = sum((group["overdue"] for group in groups), ZERO)
    return data
