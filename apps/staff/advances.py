"""Advances to staff, and one person's account with the shop."""

from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.accounting import books
from apps.accounting.forms import already_saved, money_fields, row, statement
from apps.staff.models import (
    DailyWageSettlement,
    PayrollPayment,
    PayrollRun,
    Payslip,
    StaffAdvance,
    StaffProfile,
)

ZERO = Decimal("0")


def _by_staff(queryset, field, person="staff_id") -> dict:
    return {r[person]: r["s"] for r in queryset.order_by().values(person).annotate(s=Sum(field))}


def advances_owed(restaurant, *, drafts=True) -> dict:
    """{staff id: advance still to be recovered}. A draft payslip holds its share unless drafts=False."""
    given = StaffAdvance.objects.filter(restaurant=restaurant)
    slips = Payslip.objects.filter(run__restaurant=restaurant, advance_tracked=True)
    if not drafts:
        slips = slips.exclude(run__status=PayrollRun.Status.DRAFT)
    paid = PayrollPayment.objects.filter(restaurant=restaurant, from_advance=True)
    owed = _by_staff(given.filter(kind=StaffAdvance.Kind.GIVEN), "amount")
    for taken in (
        _by_staff(given.filter(kind=StaffAdvance.Kind.RETURNED), "amount"),
        _by_staff(slips, "advance"),
        _by_staff(paid.filter(payslip__isnull=False), "amount", "payslip__staff_id"),
        _by_staff(paid.filter(daily_wage__isnull=False), "amount", "daily_wage__staff_id"),
    ):
        for person, amount in taken.items():
            owed[person] = owed.get(person, ZERO) - amount
    return {person: amount for person, amount in owed.items() if amount}


def lock_staff(staff):
    StaffProfile.objects.select_for_update(no_key=True).get(pk=staff.pk)


@transaction.atomic
def record_advance(staff, data, *, user=None) -> StaffAdvance:
    lock_staff(staff)
    earlier = already_saved(StaffAdvance, staff.restaurant, data.get("request_id"), staff_id=staff.pk)
    if earlier:
        return earlier
    kind = data.get("kind") or StaffAdvance.Kind.GIVEN
    if kind == StaffAdvance.Kind.RETURNED:
        owed = advances_owed(staff.restaurant).get(staff.pk, ZERO)
        if data["amount"] > owed:
            raise ValueError(f"{staff.name} owes only ₹{owed} in advances")
    advance = StaffAdvance.objects.create(
        staff=staff, kind=kind, amount=data["amount"], **money_fields(staff.restaurant, data, user)
    )
    books.post("staffadvance", advance, user)
    return advance


@transaction.atomic
def undo_advance(advance: StaffAdvance, *, user=None):
    lock_staff(advance.staff)
    owed = advances_owed(advance.restaurant).get(advance.staff_id, ZERO)
    if advance.kind == StaffAdvance.Kind.GIVEN and advance.amount > owed:
        raise ValueError("Part of this advance was already taken from pay")
    books.unpost("staffadvance", advance, user)
    advance.delete()


def staff_statement(staff, start, end) -> dict:
    """What the shop owes one person. A negative balance is an advance they still hold."""
    rows = []
    for wage in DailyWageSettlement.objects.filter(staff=staff, approved=True):
        hours = f" · {wage.hours.normalize():f} hours" if wage.hours else ""
        rows.append(row(wage.date, wage.created_at, f"Wage{hours}", added=wage.amount))
    slips = Payslip.objects.filter(staff=staff).exclude(run__status=PayrollRun.Status.DRAFT).select_related("run")
    for slip in slips:
        # Advances are listed as their own rows, so show the pay before they were taken off.
        earned = slip.net + (slip.advance if slip.advance_tracked else ZERO)
        day = timezone.localdate(slip.run.approved_at or slip.created_at)
        rows.append(row(day, slip.created_at, f"Salary {slip.run.period}", added=earned))
    payments = PayrollPayment.objects.filter(
        Q(payslip__staff=staff) | Q(daily_wage__staff=staff), from_advance=False
    ).select_related("payslip__run", "daily_wage")
    for payment in payments:
        what = f"salary {payment.payslip.run.period}" if payment.payslip_id else f"wage of {payment.daily_wage.date:%d %b}"
        rows.append(
            row(timezone.localdate(payment.paid_at), payment.paid_at, f"Paid {what} · {payment.method}", taken=payment.amount)
        )
    for advance in staff.advances.all():
        given = advance.kind == StaffAdvance.Kind.GIVEN
        text = f"{'Advance' if given else 'Advance returned'} · {advance.method}"
        amounts = {"taken": advance.amount} if given else {"added": advance.amount}
        rows.append(row(advance.paid_on, advance.created_at, text, advance=str(advance.id), **amounts))
    return {**statement(rows, start, end), "advance": advances_owed(staff.restaurant, drafts=False).get(staff.pk, ZERO)}


def payroll_report(restaurant, start, end) -> dict:
    """Each person's pay for a period, with what is still owed today."""
    people = []
    advances = advances_owed(restaurant, drafts=False)
    for staff in StaffProfile.objects.filter(restaurant=restaurant).order_by("name"):
        account = staff_statement(staff, start, end)
        earned = sum((r["added"] for r in account["rows"] if "advance" not in r), ZERO)
        paid = sum((r["taken"] for r in account["rows"] if "advance" not in r), ZERO)
        given = sum((r["taken"] for r in account["rows"] if "advance" in r), ZERO)
        if not (earned or paid or given or account["closing"]):
            continue
        people.append(
            {
                "staff": str(staff.id),
                "name": staff.name,
                "role": staff.role_title,
                "wage_type": staff.wage_type,
                "earned": earned,
                "paid": paid,
                "advance_given": given,
                "advance_left": advances.get(staff.pk, ZERO),
                "balance": account["closing"],
            }
        )
    total = {key: sum((p[key] for p in people), ZERO) for key in ("earned", "paid", "advance_given", "advance_left", "balance")}
    return {"from": start, "to": end, "people": people, "total": total}
