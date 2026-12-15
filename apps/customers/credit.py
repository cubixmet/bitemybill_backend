"""Customers who eat now and pay later.

What a customer owes is never stored. It is always the sum of their unpaid bills.
"""

import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import DecimalField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounting import books
from apps.accounting.forms import already_saved, money_fields, row, statement
from apps.customers.models import CustomerReceipt, CustomerStatement, RestaurantCustomer
from apps.orders.models import Order, OrderPayment

ZERO = Decimal("0")
MONEY = DecimalField(max_digits=14, decimal_places=2)
OWED = F("total") - F("returned_amount") - F("amount_paid")


def unpaid_orders(**of):
    return (
        Order.objects.filter(**of)
        .exclude(status=Order.Status.CANCELLED)
        .annotate(owed=Greatest(OWED, Value(ZERO), output_field=MONEY))
        .filter(owed__gt=0)
    )


def outstanding(customer) -> Decimal:
    return unpaid_orders(customer=customer).aggregate(s=Sum("owed"))["s"] or ZERO


def with_outstanding(customers):
    total = unpaid_orders(customer=OuterRef("pk")).order_by().values("customer").annotate(s=Sum("owed")).values("s")
    return customers.annotate(outstanding=Coalesce(Subquery(total, output_field=MONEY), Value(ZERO), output_field=MONEY))


def lock_customer(customer) -> RestaurantCustomer:
    return RestaurantCustomer.objects.select_for_update(no_key=True).get(pk=customer.pk)


def find_or_add(restaurant, *, name="", phone="", user=None) -> RestaurantCustomer:
    """The customer with this phone number, or a new one. Credit is never given without a number."""
    name, phone = (name or "").strip(), (phone or "").strip()
    digits = "".join(c for c in phone if c.isdigit())
    if not 7 <= len(digits) <= 15:
        raise ValidationError({"customer_phone": "Enter the customer's phone number"})
    people = RestaurantCustomer.objects.filter(restaurant=restaurant)
    # +91 98470 11111 and 9847011111 are the same person.
    same = people.filter(phone__endswith=digits[-10:]) if len(digits) >= 10 else people.filter(phone=digits)
    found = same.filter(deleted_at__isnull=True).order_by("created_at").first()
    if found:
        return found
    if not name:
        raise ValidationError({"customer_name": "Enter the customer's name"})
    phone = digits[-10:] if len(digits) >= 10 else digits
    customer, _ = people.update_or_create(
        restaurant=restaurant,
        phone=phone,
        defaults={"name": name[:120], "deleted_at": None},
        create_defaults={"name": name[:120], "created_by": user, "source": RestaurantCustomer.Source.POS},
    )
    return customer


def open_credit(customer):
    """Let this customer pay later. Someone a manager refused stays refused."""
    if customer.credit_enabled:
        return
    if customer.credit_blocked:
        raise ValueError(f"A manager switched off credit for {customer.name}")
    customer.credit_enabled = True
    customer.save(update_fields=["credit_enabled", "updated_at"])


def check_credit(customer, extra: Decimal):
    """May this customer take `extra` more on credit? Call with the customer locked."""
    if not customer.credit_enabled:
        raise ValueError(f"Credit is not switched on for {customer.name}")
    if customer.credit_limit is None:
        return
    owed = outstanding(customer)
    if owed + extra > customer.credit_limit:
        raise ValueError(f"{customer.name} owes ₹{owed} and the limit is ₹{customer.credit_limit}")


@transaction.atomic
def receive_money(customer, data, *, user=None) -> CustomerReceipt:
    """Share one amount over the customer's unpaid bills, oldest first."""
    from apps.orders.payments import refresh
    from apps.orders.services import finish_if_paid

    customer = lock_customer(customer)
    earlier = already_saved(CustomerReceipt, customer.restaurant, data.get("request_id"), customer_id=customer.pk)
    if earlier:
        return earlier
    ids = list(unpaid_orders(customer=customer).order_by("placed_at", "id").values_list("pk", flat=True))
    locked = Order.objects.select_for_update(no_key=True).filter(pk__in=ids).order_by("placed_at", "id")
    bills = [order for order in locked if order.balance > 0]
    owed, left = sum((order.balance for order in bills), ZERO), data["amount"]
    if left > owed:
        raise ValueError(f"{customer.name} owes only ₹{owed}")
    receipt = CustomerReceipt.objects.create(
        customer=customer, amount=left, **money_fields(customer.restaurant, data, user)
    )
    for order in bills:
        part = min(left, order.balance)
        if part <= 0:
            break
        OrderPayment.objects.create(
            restaurant=customer.restaurant,
            created_by=user,
            order=order,
            method=receipt.method,
            account=receipt.account,
            amount=part,
            paid_on=receipt.paid_on,
            reference=receipt.reference,
            note=receipt.note,
            receipt=receipt,
        )
        refresh(order)
        finish_if_paid(order, user)
        left -= part
    books.post("customerreceipt", receipt, user)
    return receipt


@transaction.atomic
def undo_receipt(receipt: CustomerReceipt, *, user=None):
    from apps.orders.payments import refresh

    lock_customer(receipt.customer)
    orders = list(
        Order.objects.select_for_update(no_key=True, of=("self",))
        .filter(pk__in=receipt.payments.values("order_id"))
        .order_by("placed_at", "id")
    )
    for order in orders:
        part = sum((p.amount for p in receipt.payments.filter(order=order)), ZERO)
        if part > order.amount_paid:
            raise ValueError(f"Part of this money was already given back on {order.number}")
    receipt.payments.all().delete()
    for order in orders:
        refresh(order)
    books.unpost("customerreceipt", receipt, user)
    receipt.delete()


# --- reports -------------------------------------------------------------------------------------


def customer_statement(customer, start, end) -> dict:
    rows = []
    orders = Order.objects.filter(customer=customer)
    for order in orders.exclude(status=Order.Status.CANCELLED):
        rows.append(
            row(
                timezone.localdate(order.placed_at),
                order.placed_at,
                f"Bill {order.number}",
                added=order.total - order.returned_amount,
                order=str(order.id),
            )
        )
    direct = OrderPayment.objects.filter(order__customer=customer, receipt__isnull=True).select_related("order")
    for payment in direct:
        back = payment.kind == OrderPayment.Kind.REFUND
        text = f"{'Given back' if back else 'Paid'} for {payment.order.number} · {payment.method}"
        amounts = {"added": payment.amount} if back else {"taken": payment.amount}
        rows.append(row(payment.paid_on, payment.created_at, text, reference=payment.reference, **amounts))
    for receipt in customer.receipts.all():
        rows.append(
            row(
                receipt.paid_on,
                receipt.created_at,
                f"Received · {receipt.method}",
                taken=receipt.amount,
                reference=receipt.reference,
                receipt=str(receipt.id),
            )
        )
    return {**statement(rows, start, end), "outstanding": outstanding(customer)}


def credit_report(restaurant, today=None) -> dict:
    """Who owes money, and for how long."""
    today = today or timezone.localdate()
    people = {}
    bills = unpaid_orders(restaurant=restaurant, customer__isnull=False).select_related("customer").order_by("placed_at")
    for order in bills:
        customer = order.customer
        person = people.setdefault(
            customer.pk,
            {
                "id": str(customer.id),
                "name": customer.name,
                "phone": customer.phone,
                "credit_limit": customer.credit_limit,
                "outstanding": ZERO,
                "bills": 0,
                "oldest": timezone.localdate(order.placed_at),
                "late": ZERO,
                "ages": {"0-30": ZERO, "31-60": ZERO, "61-90": ZERO, "90+": ZERO},
            },
        )
        days = (today - timezone.localdate(order.placed_at)).days
        person["outstanding"] += order.owed
        person["bills"] += 1
        person["late"] += order.owed if days > customer.credit_days else ZERO
        person["ages"]["0-30" if days <= 30 else "31-60" if days <= 60 else "61-90" if days <= 90 else "90+"] += order.owed
    # Unpaid bills with nobody's name on them still count as money owed.
    unnamed = unpaid_orders(restaurant=restaurant, customer__isnull=True).aggregate(s=Sum("owed"))["s"] or ZERO
    rows = sorted(people.values(), key=lambda person: -person["outstanding"])
    return {"customers": rows, "total": sum((r["outstanding"] for r in rows), ZERO), "without_customer": unnamed}


def month_of(day: date) -> tuple[date, date]:
    return day.replace(day=1), day.replace(day=calendar.monthrange(day.year, day.month)[1])


def issue_statement(customer, start: date) -> CustomerStatement:
    """Fix a finished month's figures. Asking again returns the same statement."""
    start, end = month_of(start)
    if end >= timezone.localdate():
        raise ValueError("This month is not finished yet")
    account = customer_statement(customer, start, end)
    issued, _ = CustomerStatement.objects.get_or_create(
        customer=customer,
        period_start=start,
        defaults={
            "restaurant": customer.restaurant,
            "period_end": end,
            "opening": account["opening"],
            "billed": account["added"],
            "received": account["taken"],
            "closing": account["closing"],
            "due_on": timezone.localdate() + timedelta(days=customer.credit_days),
        },
    )
    return issued


def issue_monthly_statements(restaurant, today=None) -> list[CustomerStatement]:
    """Last month's statements for customers billed monthly. Runs daily and skips the ones already made."""
    today = today or timezone.localdate()
    start = month_of(today.replace(day=1) - timedelta(days=1))[0]
    customers = RestaurantCustomer.objects.filter(
        restaurant=restaurant, monthly_statement=True, deleted_at__isnull=True
    ).exclude(statements__period_start=start)
    made = []
    for customer in customers:
        issued = issue_statement(customer, start)
        if issued.closing or issued.billed or issued.received:
            made.append(issued)
    return made


def statement_status(issued: CustomerStatement) -> dict:
    """What has been paid against a statement since it was sent."""
    later = issued.period_end + timedelta(days=1)
    after = customer_statement(issued.customer, later, max(later, timezone.localdate()))
    left = max(issued.closing - after["taken"], ZERO)
    if left <= 0:
        status = "paid"
    elif issued.due_on < timezone.localdate():
        status = "overdue"
    else:
        status = "partial" if left < issued.closing else "unpaid"
    return {"left": left, "status": status}
