"""Bills to pay, and bills that come again.

An upcoming bill is only a reminder. It becomes money the shop owes when someone confirms
the amount, and it is paid only when a payment is recorded.
"""

import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.accounting import books
from apps.accounting.forms import already_saved, money_fields
from apps.expenses.models import Bill, BillPayment, RecurringBill

ZERO = Decimal("0")


def add_months(day: date, months: int) -> date:
    """The 31st becomes the last day of a short month."""
    months += day.month - 1
    year, month = day.year + months // 12, months % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def due_dates(rule: RecurringBill, until: date):
    """Every due date from the first one."""
    Every = RecurringBill.Frequency
    step, number = max(rule.interval, 1), 0
    while True:
        first = rule.first_due
        if rule.frequency in (Every.DAILY, Every.WEEKLY):
            day = first + timedelta(days=number * step * (7 if rule.frequency == Every.WEEKLY else 1))
        else:
            day = add_months(first, number * step * (12 if rule.frequency == Every.YEARLY else 1))
        if day > until or (rule.ends_on and day > rule.ends_on):
            return
        yield day
        number += 1


def _horizon(rule, today):
    # Daily bills fill the list quickly, so show fewer of them ahead.
    ahead = 7 if rule.frequency == RecurringBill.Frequency.DAILY else 35
    return today + timedelta(days=max(ahead, rule.remind_days))


def make_upcoming(restaurant, today=None) -> int:
    """Create the upcoming bills that are not there yet. Safe to run any number of times."""
    today = today or timezone.localdate()
    made = 0
    rules = RecurringBill.objects.filter(restaurant=restaurant, is_active=True)
    for pk in rules.values_list("pk", flat=True):
        with transaction.atomic():
            rule = RecurringBill.objects.select_for_update().get(pk=pk)
            until = _horizon(rule, today)
            if rule.made_until and rule.made_until >= until:
                continue
            for day in due_dates(rule, until):
                if rule.made_until and day <= rule.made_until:
                    continue
                _, created = Bill.objects.get_or_create(
                    recurring=rule,
                    due_date=day,
                    defaults={
                        "restaurant": restaurant,
                        "created_by": rule.created_by,
                        "category": rule.category,
                        "payee": rule.payee,
                        "amount": rule.amount,
                        "bill_date": day,
                        "note": rule.note,
                    },
                )
                made += created
            rule.made_until = until
            rule.save(update_fields=["made_until", "updated_at"])
    return made


@transaction.atomic
def rule_changed(rule: RecurringBill):
    """Rebuild the bills nobody has confirmed yet. Confirmed, paid and skipped bills stay."""
    waiting = rule.bills.filter(confirmed_at__isnull=True, cancelled_at__isnull=True)
    waiting.filter(due_date__gte=timezone.localdate()).delete()
    if not rule.is_active:
        return
    last = rule.bills.aggregate(last=Max("due_date"))["last"]
    rule.made_until = last
    rule.save(update_fields=["made_until", "updated_at"])
    make_upcoming(rule.restaurant)


def _lock(bill):
    Bill.objects.select_for_update(no_key=True).get(pk=bill.pk)
    bill.refresh_from_db()
    if bill.cancelled_at:
        raise ValueError("This bill was cancelled")


@transaction.atomic
def confirm_bill(bill: Bill, *, amount=None, due_date=None, bill_date=None, reference=None, user=None) -> Bill:
    """Say what is really owed. Also corrects the amount of a confirmed bill."""
    _lock(bill)
    amount = bill.amount if amount is None else amount
    if not amount or amount <= 0:
        raise ValueError("Enter the amount on the bill")
    if amount < bill.amount_paid:
        raise ValueError(f"₹{bill.amount_paid} is already paid on this bill")
    bill.amount = amount
    bill.due_date = due_date or bill.due_date
    today = timezone.localdate()
    bill.bill_date = bill_date or (bill.bill_date if bill.confirmed_at else min(bill.bill_date, today))
    if reference is not None:
        bill.reference = reference
    bill.confirmed_at = bill.confirmed_at or timezone.now()
    bill.save()
    books.post("bill", bill, user)
    return bill


@transaction.atomic
def pay_bill(bill: Bill, data, *, user=None) -> BillPayment:
    _lock(bill)
    earlier = already_saved(BillPayment, bill.restaurant, data.get("request_id"), bill_id=bill.pk)
    if earlier:
        return earlier
    if not bill.confirmed_at:
        raise ValueError("Confirm the amount of this bill first")
    if data["amount"] > bill.balance:
        raise ValueError(f"Only ₹{bill.balance} is left to pay on this bill")
    payment = BillPayment.objects.create(
        bill=bill, amount=data["amount"], **money_fields(bill.restaurant, data, user)
    )
    bill.amount_paid += payment.amount
    bill.save(update_fields=["amount_paid", "updated_at"])
    books.post("billpayment", payment, user)
    return payment


@transaction.atomic
def undo_bill_payment(payment: BillPayment, *, user=None):
    bill = payment.bill
    _lock(bill)
    bill.amount_paid -= payment.amount
    bill.save(update_fields=["amount_paid", "updated_at"])
    books.unpost("billpayment", payment, user)
    payment.delete()


@transaction.atomic
def cancel_bill(bill: Bill, *, user=None):
    """Skip an upcoming bill, or drop one that was confirmed by mistake."""
    _lock(bill)
    if bill.amount_paid:
        raise ValueError("This bill has payments. Undo them first")
    bill.cancelled_at = timezone.now()
    bill.save(update_fields=["cancelled_at", "updated_at"])
    books.post("bill", bill, user)
