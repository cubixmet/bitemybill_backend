"""Money added online. A payment is credited once, whether the page or Razorpay's webhook tells us first."""

import logging
from decimal import Decimal

from django.conf import settings
from django.db import transaction

from apps.billing.models import RazorpayOrder
from apps.billing.services import apply_top_up

log = logging.getLogger(__name__)


def is_ready() -> bool:
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)


def client():
    import razorpay

    return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))


@transaction.atomic
def credit(payment: dict):
    """Add a payment that Razorpay itself described. Returns our order, or None if it is not a wallet order."""
    order = (
        RazorpayOrder.objects.select_for_update(of=("self",))
        .select_related("restaurant")
        .filter(razorpay_order_id=payment.get("order_id") or "")
        .first()
    )
    if order is None or order.status == "paid" or payment.get("status") != "captured":
        return order
    if payment.get("amount") != int(order.amount * 100) or payment.get("currency") != "INR":
        log.error("Razorpay payment %s does not match its order. Not credited", payment.get("id"))
        return order
    apply_top_up(order.restaurant, Decimal(order.amount), method="Razorpay", payment_id=payment["id"])
    order.status = "paid"
    order.save(update_fields=["status", "updated_at"])
    return order
