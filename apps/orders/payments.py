"""Money received for an order, and money given back.

Every amount is its own record. `Order.amount_paid` and `payment_status` are worked out
from those records and are never set by hand.
"""

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from apps.accounting import books
from apps.meal_plans import services as meal_plans
from apps.orders.models import Order, OrderPayment

ZERO = Decimal("0")


def already_recorded(order, request_id) -> bool:
    """The same form was sent twice, for example by a double click on a slow connection."""
    if not request_id:
        return False
    earlier = OrderPayment.objects.filter(restaurant=order.restaurant, request_id=request_id).first()
    if earlier and earlier.order_id != order.pk:
        raise ValidationError({"detail": "This payment was already recorded on another order"})
    return earlier is not None


def read_lines(rows, *, whole, method, limit, limit_message) -> list[dict]:
    """Check the amounts. With none given, the whole amount goes to one method."""
    if not rows:
        return [{"method": method or "Cash", "amount": whole}] if whole else []
    lines = []
    for row in rows:
        amount = row["amount"]
        if amount <= 0:
            raise ValidationError({"detail": "Each amount must be more than zero"})
        lines.append({**row, "method": (row.get("method") or "").strip() or "Cash"})
    if sum((line["amount"] for line in lines), ZERO) > limit:
        raise ValidationError({"detail": limit_message})
    return lines


def record(order, lines, *, kind, user, request_id=None, note="", lowers_sale=False) -> list[OrderPayment]:
    """Save the lines and post each to the books. Call with the order row locked."""
    saved = []
    for number, line in enumerate(lines):
        subscription = line.get("subscription")
        try:
            if subscription is None:
                account = books.payment_account(order.restaurant, line["method"], line.get("account"))
            else:
                account = books.subscription_account(order.restaurant)
                if kind == OrderPayment.Kind.PAYMENT:
                    subscription = meal_plans.take(subscription, order, line)
                else:
                    subscription = meal_plans.lock(subscription)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        payment = OrderPayment(
            restaurant=order.restaurant,
            created_by=user,
            order=order,
            kind=kind,
            method=meal_plans.METHOD if subscription else line["method"][:40],
            subscription=subscription,
            meals=line.get("meals") or 0,
            account=account,
            amount=line["amount"],
            lowers_sale=lowers_sale,
            reference=(line.get("reference") or "")[:80],
            note=note[:255],
            request_id=request_id,
            line_no=number,
        )
        try:
            with transaction.atomic():
                payment.save()
        except IntegrityError as exc:
            raise ValidationError({"detail": "This payment was already recorded on another order"}) from exc
        saved.append(payment)
        if subscription:
            meal_plans.refresh(subscription)
    refresh(order)
    for payment in saved:
        books.post("orderpayment", payment, user)
    return saved


def refresh(order):
    """Work out the order's payment figures again from its payments."""
    Kind = OrderPayment.Kind
    sums = {
        row["kind"]: row["total"] for row in order.payments.order_by().values("kind").annotate(total=Sum("amount"))
    }
    refunded = sums.get(Kind.REFUND, ZERO)
    order.amount_paid = sums.get(Kind.PAYMENT, ZERO) - refunded
    order.returned_amount = (
        order.payments.filter(kind=Kind.REFUND, lowers_sale=True).aggregate(s=Sum("amount"))["s"] or ZERO
    )
    modes = order.payments.filter(kind=Kind.PAYMENT).order_by("created_at", "line_no").values_list("method", flat=True)
    order.payment_mode = " + ".join(dict.fromkeys(modes))[:40] or order.payment_mode
    Status = Order.PaymentStatus
    if order.amount_paid <= 0:
        order.payment_status = Status.REFUNDED if refunded else Status.UNPAID
    elif order.balance > 0:
        order.payment_status = Status.PARTIAL
    else:
        order.payment_status = Status.PAID
    order.save(
        update_fields=["amount_paid", "returned_amount", "payment_mode", "payment_status", "updated_at"]
    )
    getattr(order, "_prefetched_objects_cache", {}).pop("payments", None)
