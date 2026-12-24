"""Changing a bill after it was made.

Every change keeps the bill as it was, as it became, who did it and why. Stock, tax, the books,
loyalty points, the kitchen and what is left to pay follow the new bill.
"""

from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from apps.accounting import books
from apps.common.realtime import publish_on_commit
from apps.orders.models import KitchenTicket, KitchenTicketItem, Order, OrderEdit, OrderItem, OrderItemModifier
from apps.orders.payments import refresh
from apps.orders.services import (
    LOCKED,
    _charge,
    _lock,
    _priced_line,
    _publish_order,
    _quantity,
    add_line,
    compute_totals,
    finish_if_paid,
    _follow_tickets,
    send_kot,
    settle_ticket,
)
from apps.orders.stock import consume_order_stock, release_part
from apps.printing import services as printing

ZERO = Decimal("0")


def _plain(number) -> str:
    return f"{Decimal(number).normalize():f}"


def reward_off(order) -> Decimal:
    """The part of the discount that came from a loyalty reward. It stays with the bill."""
    from apps.loyalty.models import RewardRedemption

    used = RewardRedemption.objects.filter(order=order, status=RewardRedemption.Status.APPLIED)
    return used.aggregate(s=Sum("amount"))["s"] or ZERO


def picture(order) -> dict:
    """The bill as it stands, kept with each edit."""
    return {
        "items": [
            {
                "name": line.name,
                "quantity": _plain(line.quantity),
                "unit_price": str(line.unit_price),
                "extras": [f"{extra.name} ₹{_plain(extra.price)}" for extra in line.modifiers.all()],
            }
            for line in order.items.order_by("created_at", "id").prefetch_related("modifiers")
        ],
        "subtotal": str(order.subtotal),
        "discount": str(order.discount),
        "tax": str(order.tax),
        "delivery_fee": str(order.delivery_fee),
        "packaging_fee": str(order.packaging_fee),
        "total": str(order.total),
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
    }


def _more(order, line, quantity) -> None:
    """More of a dish already on the bill, at the price it was billed at."""
    in_kitchen = KitchenTicketItem.objects.filter(order_item=line).exists()
    if line.stock_status == OrderItem.StockStatus.PENDING and not in_kitchen:
        line.quantity += quantity
        line.save(update_fields=["quantity", "updated_at"])
        return
    # A line of its own, so the kitchen cooks and stock gives only the extra ones.
    extra = OrderItem.objects.create(
        order=order,
        menu_item_id=line.menu_item_id,
        quantity=quantity,
        **{name: getattr(line, name) for name in ("name", "variant", "portion", "unit_price", "tax_rate", "hsn_code", "notes", "station", "components")},
    )
    for modifier in line.modifiers.all():
        OrderItemModifier.objects.create(item=extra, name=modifier.name, price=modifier.price)


def _less(order, line, quantity, *, wasted, user) -> list[KitchenTicketItem]:
    """Take some or all of a line off. Returns what the kitchen no longer has to make."""
    release_part(order, line, quantity, wasted=wasted, user=user)
    left = line.quantity - quantity
    stopped = []
    waiting = KitchenTicketItem.objects.filter(order_item=line).exclude(ticket__stage=KitchenTicket.Stage.COMPLETED)
    for dish in waiting.select_related("ticket__order"):
        gone = dish.quantity * quantity / line.quantity
        off = KitchenTicketItem(
            ticket=dish.ticket, order_item=line, menu_item_id=dish.menu_item_id, name=dish.name, quantity=gone, station=dish.station, instructions=dish.instructions
        )
        stopped.append(off)
        dish.quantity -= gone
        if left:
            dish.save(update_fields=["quantity", "updated_at"])
        else:
            dish.delete()
    if line.food_cost is not None:
        line.food_cost = (line.food_cost * left / line.quantity).quantize(Decimal("0.01"))
    line.quantity = left
    if not left:
        line.discount = ZERO
    line.save(update_fields=["quantity", "food_cost", "discount", "stock_status", "updated_at"])
    return stopped


def _change_items(order, rows, *, wasted, user):
    """`rows` is the whole bill as it should be. A line that is not listed comes off."""
    lines = {line.pk: line for line in order.items.prefetch_related("modifiers")}
    changes, stopped, wanted, new = [], [], {}, []
    for row in rows:
        quantity = _quantity(row)
        if not row.get("id"):
            new.append((row, quantity))
        elif row["id"] not in lines:
            raise ValidationError({"detail": "This bill was changed by someone else. Open it again"})
        else:
            wanted[row["id"]] = quantity
    if not wanted and not new:
        raise ValidationError({"items": "Keep at least one dish. To drop the whole bill, cancel the order"})
    for pk, line in lines.items():
        old, quantity = line.quantity, wanted.get(pk, ZERO)
        if quantity == old:
            continue
        if quantity > old:
            _more(order, line, quantity - old)
        else:
            stopped += _less(order, line, old - quantity, wasted=wasted, user=user)
        changes.append(f"{line.name}: {_plain(old)} → {_plain(quantity)}" if quantity else f"{line.name} × {_plain(old)} removed")
    for row, quantity in new:
        priced = _priced_line(order.restaurant, row)
        add_line(order, priced, row, quantity)
        changes.append(f"{priced.name} × {_plain(quantity)} added")
    return changes, stopped


def _change_charges(order, data) -> list[str]:
    changes = []
    rewards = reward_off(order)
    for name, label in (("delivery_fee", "Delivery"), ("packaging_fee", "Packaging")):
        if data.get(name) is None:
            continue
        new, old = _charge(data, name), getattr(order, name)
        if new != old:
            setattr(order, name, new)
            changes.append(f"{label}: ₹{_plain(old)} → ₹{_plain(new)}")
    old = order.discount
    by_hand = max(old - rewards, ZERO) if data.get("discount") is None else _charge(data, "discount")
    if by_hand > order.subtotal:
        raise ValidationError({"discount": f"The discount is more than the ₹{order.subtotal} of items"})
    order.discount = min(by_hand + rewards, order.subtotal)
    if order.discount != old:
        changes.append(f"Discount: ₹{_plain(old)} → ₹{_plain(order.discount)}")
    for name, label in (("customer_name", "Name"), ("customer_phone", "Phone")):
        if data.get(name) is None or order.customer_id:
            continue
        new, old = data[name].strip(), getattr(order, name)
        if new != old:
            setattr(order, name, new)
            changes.append(f"{label}: {old or 'none'} → {new or 'none'}")
    return changes


def _tell_kitchen(order, stopped, edit, user):
    tickets = {row.ticket_id: row.ticket for row in stopped}
    for pk, ticket in tickets.items():
        if not ticket.lines.exists():
            ticket.stage = KitchenTicket.Stage.COMPLETED
            ticket.save(update_fields=["stage", "updated_at"])
        else:
            settle_ticket(ticket)  # the dish taken off may have been the last one cooking
        printing.dishes_stopped(ticket, [row for row in stopped if row.ticket_id == pk], edit, user)
    if tickets:
        _follow_tickets(order)
        publish_on_commit(f"kitchen_{order.restaurant_id}", "kitchen.updated", {"order_id": str(order.pk)})


@transaction.atomic
def edit_bill(order: Order, data: dict, user=None) -> OrderEdit:
    """Change the dishes, discount, charges or guest of a bill.

    `wasted` says the dishes taken off were cooked already, so they are not put back in stock.
    `to_kitchen` sends the dishes added.
    """
    from apps.customers.credit import check_credit, lock_customer
    from apps.loyalty.services import correct_points

    reason = (data.get("reason") or "").strip()
    if not reason:
        raise ValidationError({"reason": "Say why the bill is being changed"})
    # The customer is locked before the order, the same way round as when they pay.
    customer = lock_customer(order.customer) if order.on_credit and order.customer_id else None
    _lock(order)
    if data.get("request_id"):
        earlier = OrderEdit.objects.filter(restaurant=order.restaurant, request_id=data["request_id"]).first()
        if earlier:
            return earlier
    if order.status == Order.Status.CANCELLED:
        raise ValidationError({"detail": "This order is cancelled, so its bill cannot be changed"})
    if order.locked:
        raise ValidationError({"detail": f"{LOCKED}. Give money back or reverse the bill instead"})
    if order.payment_status == Order.PaymentStatus.REFUNDED:
        raise ValidationError({"detail": "This bill was refunded, so it cannot be changed"})
    if data.get("was_total") is not None and data["was_total"] != order.total:
        raise ValidationError({"detail": "This bill was changed by someone else. Open it again"})
    if order.payments.filter(subscription__isnull=False).exists():
        raise ValidationError({"detail": "This bill was paid from a food subscription. Cancel the order and make it again"})

    before, total_before, owed_before = picture(order), order.total, order.balance
    changes, stopped = [], []
    if data.get("items") is not None:
        changes, stopped = _change_items(order, data["items"], wasted=bool(data.get("wasted")), user=user)
        compute_totals(order)
    changes += _change_charges(order, data)
    if not changes:
        raise ValidationError({"detail": "Nothing was changed"})
    order.save(
        update_fields=["discount", "delivery_fee", "packaging_fee", "customer_name", "customer_phone", "updated_at"]
    )
    compute_totals(order)

    if order.total < order.returned_amount:
        raise ValidationError({"detail": f"₹{order.returned_amount} of this bill was refunded, so it cannot go below that"})
    refresh(order)
    if customer and order.balance > owed_before:
        try:
            # What this bill owes is already counted, so only the limit itself is checked.
            check_credit(customer, ZERO)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
    books.post("order", order, user)
    if order.tickets.exists() and data.get("to_kitchen", True):
        send_kot(order, user)
    elif OrderItem.every.filter(order=order).exclude(stock_status=OrderItem.StockStatus.PENDING).exists():
        consume_order_stock(order, user)
    correct_points(order)
    if not order.balance:
        finish_if_paid(order, user)
    if order.order_type == Order.Type.DELIVERY:
        from apps.delivery.models import DeliveryJob

        DeliveryJob.objects.filter(order=order).update(fee=order.delivery_fee)
    edit = OrderEdit.objects.create(
        restaurant=order.restaurant,
        created_by=user,
        order=order,
        reason=reason[:255],
        changes=changes,
        before=before,
        after=picture(order),
        total_before=total_before,
        total_after=order.total,
        request_id=data.get("request_id"),
    )
    _tell_kitchen(order, stopped, edit, user)
    _publish_order(order)
    return edit
