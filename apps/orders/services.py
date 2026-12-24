import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import BigIntegerField, Max
from django.db.models.functions import Cast, Substr
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounting import books
from apps.common.realtime import publish_on_commit
from apps.meal_plans import services as meal_plans
from apps.meal_plans.models import MealSubscription
from apps.menu.models import MenuModifierGroup
from apps.notifications.services import notify
from apps.orders.models import KitchenTicket, KitchenTicketItem, Order, OrderEdit, OrderItem, OrderItemModifier, OrderPayment
from apps.orders.payments import already_recorded, read_lines, record, refresh
from apps.orders.stock import check_stock, consume_order_stock, release_order_stock
from apps.orders.tax import dish_rate, line_amount, share_discount, tax_breakdown
from apps.printing import services as printing


def _require_same_restaurant(model, pk, restaurant, label):
    """Reject foreign keys that belong to another restaurant (or do not exist)."""
    if not pk:
        return None
    if not model.objects.filter(pk=pk, restaurant=restaurant).exists():
        raise ValidationError({label: f"{label} does not belong to this restaurant"})
    return pk


def _decimal(value, label):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite():
        raise ValidationError({label: f"{label} must be a number"})
    return number


def _charge(data, label):
    """Discounts and fees can never be negative."""
    amount = _decimal(data.get(label) or 0, label)
    if amount < 0:
        raise ValidationError({label: f"{label} cannot be negative"})
    return amount


def _quantity(row):
    value = row.get("quantity")
    quantity = _decimal(1 if value is None else value, "quantity")
    if quantity <= 0:
        raise ValidationError({"quantity": "Quantity must be more than zero"})
    return quantity


@dataclass
class Priced:
    """A dish as it was asked for, at the menu's prices."""

    item: object
    price: Decimal  # with the size chosen, before add-ons
    variant: str = ""
    portion: Decimal = Decimal("1")
    extras: list = field(default_factory=list)  # [(name, price)]

    @property
    def name(self) -> str:
        return f"{self.item.name} ({self.variant})"[:160] if self.variant else self.item.name


def _choose_options(item, asked, *, usual=False) -> Priced:
    """Check the sizes and add-ons asked for against the dish. `usual` picks the first size when none was given."""
    groups = list(item.modifier_groups.all())
    options = [(group, option) for group in groups for option in group.options.all()]
    chosen = []
    for row in asked:
        name, pk = (row.get("name") or "").strip().lower(), str(row.get("option") or "")
        found = next((pair for pair in options if (str(pair[1].pk) == pk if pk else pair[1].name.lower() == name)), None)
        if found is None:
            raise ValidationError({"modifiers": f"Unknown modifier for {item.name}"})
        if found in chosen:
            raise ValidationError({"modifiers": f"{found[1].name} was chosen twice for {item.name}"})
        chosen.append(found)
    priced = Priced(item=item, price=item.price)
    for group in groups:
        mine = [option for owner, option in chosen if owner.pk == group.pk]
        every = list(group.options.all())
        if group.kind == MenuModifierGroup.Kind.VARIANT:
            if not mine and group.required and usual:
                mine = every[:1]
            if not mine and group.required and every:
                raise ValidationError({"modifiers": f"Choose a size for {item.name}"})
            if len(mine) > 1:
                raise ValidationError({"modifiers": f"Choose one size for {item.name}"})
            if mine:
                priced.variant, priced.price, priced.portion = mine[0].name, mine[0].price, mine[0].portion
            continue
        if group.required and not usual and len(mine) < min(max(group.min_select, 1), len(every)):
            raise ValidationError({"modifiers": f"Choose {group.name} for {item.name}"})
        if group.max_select and len(mine) > group.max_select:
            raise ValidationError({"modifiers": f"Choose at most {group.max_select} of {group.name} for {item.name}"})
        priced.extras += [(option.name, option.price) for option in mine]
    return priced


def _priced_line(restaurant, row, *, usual=False) -> Priced:
    """Use the menu's price and name. Ignore the price sent by the client."""
    from apps.menu.models import MenuItem

    pk = row.get("menu_item")
    if not pk:
        raise ValidationError({"menu_item": "Each line must be a menu item"})
    item = (
        MenuItem.objects.filter(pk=pk, restaurant=restaurant, deleted_at__isnull=True)
        .prefetch_related("components__item", "modifier_groups__options")
        .first()
    )
    if item is None:
        raise ValidationError({"menu_item": "menu_item does not belong to this restaurant"})
    if why := item.not_sold_because():
        raise ValidationError({"menu_item": f"{item.name} is not available: {why}"})
    return _choose_options(item, row.get("modifiers") or [], usual=usual)


def compute_totals(order: Order):
    """Total the bill. Each line keeps the rate it was sold at."""
    items = list(order.items.order_by("created_at", "id").prefetch_related("modifiers"))
    amounts = [line_amount(item) for item in items]
    subtotal = sum(amounts, Decimal("0"))
    for item, share in zip(items, share_discount(amounts, order.discount)):
        if item.discount != share:
            item.discount = share
            item.save(update_fields=["discount", "updated_at"])
    lines = [(item.tax_rate, amount) for item, amount in zip(items, amounts)]
    rows = tax_breakdown(lines, order.discount, order.tax_inclusive)
    tax = sum((row["tax"] for row in rows), Decimal("0"))
    taxable = sum((row["taxable"] for row in rows), Decimal("0"))
    order.subtotal = subtotal
    order.tax = tax
    order.tax_lines = [{name: str(value) for name, value in row.items()} for row in rows]
    order.total = taxable + tax + order.delivery_fee + order.packaging_fee
    order.save(update_fields=["subtotal", "tax", "tax_lines", "total", "updated_at"])
    return order


def next_order_number(restaurant):
    """Next number after the highest one in use. Call inside a transaction.

    Locking the restaurant row makes simultaneous orders wait their turn. Counting
    rows instead would repeat a number after any order is deleted.
    """
    from apps.restaurants.models import Restaurant

    Restaurant.objects.select_for_update(no_key=True).get(pk=restaurant.pk)
    prefix = restaurant.order_prefix or "BB"
    highest = (
        Order.objects.filter(restaurant=restaurant, number__regex=rf"^{re.escape(prefix)}-[0-9]{{1,15}}$")
        .annotate(sequence=Cast(Substr("number", len(prefix) + 2), BigIntegerField()))
        .aggregate(highest=Max("sequence"))["highest"]
    )
    return f"{prefix}-{max(highest or 0, 1000) + 1}"


def add_line(order, priced: Priced, row, quantity, price=None) -> OrderItem:
    item = priced.item
    line = OrderItem.objects.create(
        order=order,
        menu_item=item,
        name=priced.name,
        variant=priced.variant,
        portion=priced.portion,
        quantity=quantity,
        unit_price=priced.price if price is None else price,
        tax_rate=dish_rate(item, order.restaurant),
        hsn_code=item.hsn_code,
        notes=row.get("notes") or "",
        station=item.station or row.get("station") or "",
        components=[
            {
                "menu_item": str(part.item_id),
                "name": part.item.name,
                "quantity": f"{part.quantity.normalize():f}",
                "price": str(part.item.price),
                "station": part.item.station,
            }
            for part in (item.components.all() if item.is_combo else [])
        ],
    )
    for name, extra in priced.extras:
        OrderItemModifier.objects.create(item=line, name=name, price=extra)
    return line


def _guest(restaurant, data, user):
    """The saved customer behind the phone number typed at the till. A new number becomes a new customer."""
    from apps.customers.credit import find_or_add

    phone = (data.get("customer_phone") or "").strip()
    if data.get("customer") or not phone or user is None or data.get("channel", Order.Channel.POS) != Order.Channel.POS:
        return
    customer = find_or_add(restaurant, name=(data.get("customer_name") or "").strip() or phone, phone=phone, user=user)
    data["customer"], data["customer_phone"] = customer.pk, customer.phone
    data["customer_name"] = (data.get("customer_name") or "").strip() or customer.name


@transaction.atomic
def create_order(*, restaurant, user, data: dict, agreed_total=None) -> Order:
    """`agreed_total` is a price settled beforehand, GST included, such as one meal of a subscription."""
    from apps.customers.models import RestaurantCustomer
    from apps.orders.models import DiningTable, TableSession
    from apps.restaurants.models import Restaurant

    if data.get("request_id"):
        # Wait for an identical request that is still being saved, then return its order.
        Restaurant.objects.select_for_update(no_key=True).get(pk=restaurant.pk)
        earlier = Order.objects.filter(restaurant=restaurant, request_id=data["request_id"]).first()
        if earlier and earlier.created_by_id != getattr(user, "pk", None):
            raise ValidationError({"detail": "This order was already sent by someone else"})
        if earlier:
            return earlier
    items_data = data.pop("items", None) or []
    if not items_data:
        raise ValidationError({"items": "Add at least one item"})
    quantities = [_quantity(row) for row in items_data]
    discount = _charge(data, "discount")
    delivery_fee = _charge(data, "delivery_fee")
    packaging_fee = _charge(data, "packaging_fee")
    _guest(restaurant, data, user)
    session_id = _require_same_restaurant(TableSession, data.get("session"), restaurant, "session")
    table_id = _require_same_restaurant(DiningTable, data.get("table"), restaurant, "table")
    if session_id and not table_id:
        table_id = TableSession.objects.values_list("table_id", flat=True).get(pk=session_id)
    customer_id = _require_same_restaurant(RestaurantCustomer, data.get("customer"), restaurant, "customer")
    # A meal of a subscription has no one to ask about sizes, so it is the usual one.
    priced = [_priced_line(restaurant, row, usual=agreed_total is not None) for row in items_data]
    prices = [line.price for line in priced]
    if agreed_total is not None:
        prices, discount = meal_plans.share_price(list(zip(prices, quantities)), agreed_total)
    order = Order.objects.create(
        restaurant=restaurant,
        created_by=user,
        number=data.get("number") or next_order_number(restaurant),
        order_type=data["order_type"],
        channel=data.get("channel", Order.Channel.POS),
        session_id=session_id,
        table_id=table_id,
        customer_id=customer_id,
        customer_name=data.get("customer_name") or "",
        customer_phone=data.get("customer_phone") or "",
        notes=data.get("notes") or "",
        request_id=data.get("request_id"),
        discount=discount,
        delivery_fee=delivery_fee,
        packaging_fee=packaging_fee,
        payment_mode=data.get("payment_mode") or "",
        delivery_address=data.get("delivery_address") or "",
        status=data.get("status") or Order.Status.PENDING,
        tax_inclusive=agreed_total is not None
        or bool(getattr(getattr(restaurant, "settings", None), "tax_inclusive", False)),
    )
    for row, quantity, price, line in zip(items_data, quantities, prices, priced):
        add_line(order, line, row, quantity, price)
    compute_totals(order)
    if agreed_total is None and discount > order.subtotal:
        raise ValidationError({"discount": f"The discount is more than the ₹{order.subtotal} of items"})
    if data.get("reward"):
        _use_reward(order, data["reward"])
    check_stock(order)
    books.post("order", order, user)
    # Delivery orders get a job so Growth → Delivery + delivery-done customers stay in sync
    if order.order_type == Order.Type.DELIVERY:
        from apps.delivery.models import DeliveryJob

        DeliveryJob.objects.get_or_create(
            order=order,
            defaults={
                "restaurant": restaurant,
                "address": order.delivery_address or "",
                "fee": order.delivery_fee,
            },
        )
        if order.customer_id:
            RestaurantCustomer.objects.filter(pk=order.customer_id, source=RestaurantCustomer.Source.WALK_IN).update(
                source=RestaurantCustomer.Source.DELIVERY
            )
    publish_on_commit(f"orders_{restaurant.id}", "order.created", {"id": str(order.id), "number": order.number})
    return order


def _use_reward(order: Order, reward_id):
    from apps.loyalty.models import Reward
    from apps.loyalty.services import use_reward

    reward = Reward.objects.filter(restaurant=order.restaurant, pk=reward_id).select_related("menu_item").first()
    if reward is None:
        raise ValidationError({"reward": "This reward was not found"})
    order.discount += use_reward(order, reward)
    order.save(update_fields=["discount", "updated_at"])
    compute_totals(order)


def _lock(order: Order):
    """Hold the order row and read its current state, so two screens cannot clash."""
    Order.objects.select_for_update(no_key=True).get(pk=order.pk)
    order.refresh_from_db(
        fields=[
            "status", "payment_status", "payment_mode", "amount_paid", "returned_amount", "on_credit", "completed_at",
            "subtotal", "discount", "tax", "tax_lines", "delivery_fee", "packaging_fee", "total",
        ]
    )


def _publish_order(order: Order):
    payload = {"id": str(order.id), "status": order.status, "payment_status": order.payment_status}
    publish_on_commit(f"order_{order.id}", "order.updated", payload)
    publish_on_commit(f"orders_{order.restaurant_id}", "order.updated", payload)


def maybe_earn_loyalty(order: Order):
    """Credit loyalty points once when an order reaches completed + paid."""
    if order.status != Order.Status.COMPLETED:
        return None
    if order.payment_status != Order.PaymentStatus.PAID:
        return None
    if not order.customer_id:
        return None
    from apps.loyalty.services import earn_for_order

    return earn_for_order(order)


@transaction.atomic
def send_kot(order: Order, user=None):
    """Send items the kitchen has not seen yet.

    Sending again (a reprint, a double tap, a retry) returns the existing ticket
    instead of asking the kitchen to cook the order twice.
    """
    _lock(order)
    if order.status == Order.Status.CANCELLED:
        raise ValidationError({"detail": "This order is cancelled"})
    sent = KitchenTicketItem.objects.filter(ticket__order=order).values("order_item_id")
    new_items = list(order.items.exclude(pk__in=sent).prefetch_related("modifiers"))
    if not new_items:
        ticket = order.tickets.order_by("-created_at").first()
        if ticket is None:
            raise ValidationError({"detail": "This order has no items"})
        return ticket
    ticket = KitchenTicket.objects.create(
        restaurant=order.restaurant,
        created_by=user,
        order=order,
        note=order.notes[:255],
    )
    for item in new_items:
        # Each part of a combo is its own line, so it reaches the station that cooks it.
        parts = [
            (f"{c['name']} ({item.name})", item.quantity * Decimal(c["quantity"]), c["station"], c.get("menu_item"))
            for c in item.components
        ]
        for name, quantity, station, dish in parts or [(item.name, item.quantity, item.station, item.menu_item_id)]:
            KitchenTicketItem.objects.create(
                ticket=ticket,
                order_item=item,
                menu_item_id=dish,
                name=name[:160],
                quantity=quantity,
                station=station or item.station,
                instructions=", ".join(filter(None, [item.notes, *(m.name for m in item.modifiers.all())]))[:255],
            )
        item.kitchen_status = "queued"
        item.save(update_fields=["kitchen_status"])
    consume_order_stock(order, user)
    after = {
        Order.Status.PENDING: Order.Status.CONFIRMED,
        # More dishes were ordered, so the order as a whole is not ready or served any more.
        Order.Status.READY: Order.Status.PREPARING,
        Order.Status.SERVED: Order.Status.PREPARING,
    }.get(order.status)
    if after:
        order.status = after
        order.save(update_fields=["status", "updated_at"])
    payload = {"id": str(ticket.id), "order_id": str(order.id), "number": order.number}
    publish_on_commit(f"kitchen_{order.restaurant_id}", "kitchen.ticket", payload)
    publish_on_commit(f"orders_{order.restaurant_id}", "order.updated", payload)
    if order.session_id:
        publish_on_commit(f"table_session_{order.session_id}", "order.updated", payload)
    publish_on_commit(f"order_{order.id}", "order.updated", {"status": order.status})
    printing.ticket_sent(ticket, user)
    return ticket


@transaction.atomic
def collect_payment(
    order: Order,
    payment_mode="",
    user=None,
    *,
    payments=None,
    request_id=None,
    on_credit=False,
    customer=None,
    customer_name="",
    customer_phone="",
    may_open_credit=False,
    discount=None,
):
    """Take one or more payments. With no amounts, the whole balance is paid by `payment_mode`.

    The order is finished when nothing is left to pay, or when `on_credit` puts the rest on
    the customer's account. Someone who `may_open_credit` can give credit to a person it was
    never switched on for, and to a new one, by name and phone. `discount` is rupees off, given
    at the counter before anything is paid.
    """
    if on_credit:
        customer = _credit_customer(order, customer, customer_name, customer_phone, user)
    _lock(order)
    if already_recorded(order, request_id) or (on_credit and order.on_credit and not payments):
        return order
    if order.status == Order.Status.CANCELLED:
        raise ValidationError({"detail": "This order is cancelled and cannot be paid"})
    if order.payment_status in (Order.PaymentStatus.PAID, Order.PaymentStatus.REFUNDED):
        raise ValidationError({"detail": f"This order is already {order.get_payment_status_display().lower()}"})
    if discount:
        _discount_at_counter(order, discount, user)
    balance = order.balance
    lines = read_lines(
        payments,
        whole=Decimal("0") if on_credit else balance,
        method=payment_mode or order.payment_mode,
        limit=balance,
        limit_message=f"That is more than the ₹{balance} left to pay",
    )
    consume_order_stock(order, user)
    record(order, lines, kind=OrderPayment.Kind.PAYMENT, user=user, request_id=request_id)
    if on_credit and order.balance:
        _put_on_credit(order, customer, may_open_credit)
    elif on_credit and not order.customer_id:
        _put_name(order, customer)  # they paid it all after all; the bill still carries their name
    finish_if_paid(order, user)
    if not order.balance or order.on_credit:
        printing.bill_paid(order, user)
    return order


def _discount_at_counter(order, discount, user):
    if order.amount_paid or order.returned_amount or order.on_credit:
        raise ValidationError({"discount": "This bill already has a payment. Use Edit bill to change its discount"})
    if discount < 0:
        raise ValidationError({"discount": "The discount cannot be negative"})
    if order.discount + discount > order.subtotal:
        raise ValidationError({"discount": f"The discount is more than the ₹{order.subtotal} of items"})
    order.discount += discount
    order.save(update_fields=["discount", "updated_at"])
    compute_totals(order)
    books.post("order", order, user)


def _credit_customer(order, customer, name, phone, user):
    """Lock the customer before the order, the same way round as when they pay."""
    from apps.customers.credit import find_or_add, lock_customer
    from apps.customers.models import RestaurantCustomer

    if not customer and (phone or name):
        return lock_customer(find_or_add(order.restaurant, name=name, phone=phone, user=user))
    pk = customer or order.customer_id
    found = RestaurantCustomer.objects.filter(pk=pk, restaurant=order.restaurant, deleted_at__isnull=True).first()
    if found is None:
        raise ValidationError({"customer": "Choose the customer who will pay later"})
    return lock_customer(found)


def _put_on_credit(order, customer, may_open_credit=False):
    from apps.customers.credit import check_credit, open_credit

    already_theirs = order.balance if order.customer_id == customer.pk else Decimal("0")
    try:
        if may_open_credit:
            open_credit(customer)
        check_credit(customer, order.balance - already_theirs)
    except ValueError as exc:
        raise ValidationError({"detail": str(exc)}) from exc
    order.on_credit = True
    _put_name(order, customer)


def _put_name(order, customer):
    order.customer = customer
    order.customer_name = order.customer_name or customer.name
    order.customer_phone = order.customer_phone or customer.phone
    order.save(update_fields=["customer", "customer_name", "customer_phone", "on_credit", "updated_at"])


def finish_if_paid(order: Order, user=None):
    """Close an order that is settled. One left on credit is closed too, and stays unpaid."""
    if not order.balance or order.on_credit:
        if not order.balance:
            # A bill of ₹0 has no payment, but it is settled.
            order.payment_status = Order.PaymentStatus.PAID
        if order.order_type == Order.Type.DINE_IN or order.status in (
            Order.Status.READY,
            Order.Status.PICKED_UP,
            Order.Status.SERVED,
        ):
            order.status = Order.Status.COMPLETED
        order.completed_at = order.completed_at or timezone.now()
        order.save(update_fields=["payment_status", "status", "completed_at", "updated_at"])
    maybe_earn_loyalty(order)
    _publish_order(order)


def _back_to_subscription(pk, taken, amount=None):
    paid, meals = taken
    amount = paid if amount is None else amount
    # A part refund, say for one spoiled dish, returns its value but not a whole meal.
    return {
        "method": meal_plans.METHOD,
        "subscription": MealSubscription.objects.get(pk=pk),
        "amount": amount,
        "meals": meals if amount == paid else 0,
    }


def _split_refund(order, refunds, method):
    """What came from a subscription goes back to it, never out as cash."""
    taken = meal_plans.paid_from(order)
    if not taken:
        return refunds, method
    in_money = order.amount_paid - sum((amount for amount, _ in taken.values()), Decimal("0"))
    if not refunds:
        refunds = [{"method": method, "amount": in_money}] if in_money else []
        return refunds + [_back_to_subscription(*row) for row in taken.items()], method
    lines, cash = [], Decimal("0")
    for line in refunds:
        if (line.get("method") or "").strip() != meal_plans.METHOD:
            cash += line["amount"]
            lines.append(line)
            continue
        left = line["amount"]
        for pk, (paid, meals) in taken.items():
            part = min(left, paid)
            if part > 0:
                lines.append(_back_to_subscription(pk, (paid, meals), part))
                left -= part
        if left:
            raise ValidationError({"detail": f"₹{left} of that was not paid from a subscription"})
    if cash > in_money:
        raise ValidationError(
            {"detail": f"Only ₹{in_money} was paid in money. Give the rest back to the subscription"}
        )
    return lines, method


@transaction.atomic
def refund_order(order: Order, *, refunds=None, method="", reason="", user=None, request_id=None):
    """Give money back.

    On a cancelled order this returns what was paid. On any other order it also lowers the
    sale, for example when one dish was spoiled.
    """
    _lock(order)
    if already_recorded(order, request_id):
        return order
    # A bill that was edited down leaves money to give back. Its sale is lower already.
    owed_back = order.refund_due if order.status != Order.Status.CANCELLED else Decimal("0")
    if owed_back:
        refunds = refunds or [{"method": method, "amount": owed_back}]
    refunds, method = _split_refund(order, refunds, method)
    if order.amount_paid <= 0:
        raise ValidationError({"detail": "There is no payment to give back on this order"})
    cancelled = order.status == Order.Status.CANCELLED
    if not cancelled and not owed_back and not reason.strip():
        raise ValidationError({"reason": "Say why the money is being given back"})
    keep = _record_correction(order, OrderEdit.Kind.REFUND, reason, user) if order.locked and not cancelled and not owed_back else None
    lines = read_lines(
        refunds,
        whole=order.amount_paid,
        method=method,
        limit=owed_back or order.amount_paid,
        limit_message=f"Give back the ₹{owed_back} left over from the edited bill first"
        if owed_back
        else f"Only ₹{order.amount_paid} was paid on this order",
    )
    record(
        order,
        lines,
        kind=OrderPayment.Kind.REFUND,
        user=user,
        request_id=request_id,
        note=reason.strip() or ("Bill edited" if owed_back else ""),
        lowers_sale=not cancelled and not owed_back,
    )
    if not cancelled:
        books.post("order", order, user)
    if keep:
        keep([f"₹{sum(line['amount'] for line in lines):.2f} given back"])
    _publish_order(order)
    return order


LOCKED = "This bill is locked, because it was finished more than 24 hours ago"


def _record_correction(order, kind, reason, user):
    """Keep the locked bill as it was. Returns a function to call when the correction is done."""
    from apps.orders.editing import picture

    if not reason.strip():
        raise ValidationError({"reason": "Say why this locked bill is being corrected"})
    before, total = picture(order), order.amount_due

    def done(changes):
        OrderEdit.objects.create(
            restaurant=order.restaurant,
            created_by=user,
            order=order,
            kind=kind,
            reason=reason.strip()[:255],
            changes=changes,
            before=before,
            after=picture(order),
            total_before=total,
            total_after=order.amount_due,
        )

    return done


@transaction.atomic
def cancel_order(order: Order, *, by_customer=False, user=None, reason=""):
    """A locked bill is reversed the same way, but only with a reason, and the bill before it is kept."""
    _lock(order)
    if order.status == Order.Status.CANCELLED:
        return order
    if order.locked and by_customer:
        raise ValidationError({"detail": LOCKED})
    keep = _record_correction(order, OrderEdit.Kind.CANCEL, reason, user) if order.locked else None
    if by_customer:
        started = order.tickets.exclude(stage=KitchenTicket.Stage.NEW).exists()
        waiting = order.status in (Order.Status.PENDING, Order.Status.CONFIRMED)
        if started or not waiting or order.payment_status != Order.PaymentStatus.UNPAID:
            raise ValidationError(
                {"detail": "This order can no longer be cancelled here. Please call the restaurant."}
            )
    release_order_stock(order, user)
    order.status = Order.Status.CANCELLED
    order.cancelled_at = timezone.now()
    order.save(update_fields=["status", "cancelled_at", "updated_at"])
    refresh(order)
    from apps.loyalty.services import undo_order

    undo_order(order)
    # Meals go back to the subscription at once. Money waits for someone to hand it over.
    meals = [_back_to_subscription(*row) for row in meal_plans.paid_from(order).items()]
    if meals:
        record(order, meals, kind=OrderPayment.Kind.REFUND, user=user, note="Order cancelled")
    books.post("order", order, user)
    from apps.delivery.models import DeliveryJob

    DeliveryJob.objects.filter(order=order).exclude(status=DeliveryJob.Status.DELIVERED).update(
        status=DeliveryJob.Status.CANCELLED
    )
    _publish_order(order)
    publish_on_commit(f"kitchen_{order.restaurant_id}", "kitchen.updated", {"order_id": str(order.id)})
    printing.order_cancelled(order, user)
    if keep:
        keep(["Whole bill reversed"])
    if by_customer:
        notify(
            order.restaurant,
            "order_cancelled",
            f"Order {order.number} was cancelled",
            f"{order.customer_name or 'The customer'} cancelled it in the app. Do not prepare it.",
            key=f"order:{order.pk}:cancelled",
        )
    else:
        tell_customer(order)
    return order


# What a customer hears about an order they placed in the app.
_CUSTOMER_NEWS = {
    Order.Status.PREPARING: "is being prepared",
    Order.Status.READY: "is ready",
    Order.Status.OUT_FOR_DELIVERY: "is on the way",
    Order.Status.CANCELLED: "was cancelled by the restaurant",
}


def tell_customer(order: Order):
    news = _CUSTOMER_NEWS.get(order.status)
    placed_online = order.channel in (Order.Channel.PWA, Order.Channel.QR)
    if not news or not placed_online or not order.customer_id or not order.customer.user_id:
        return
    notify(
        order.restaurant,
        "order_update",
        f"Your order {order.number} {news}",
        order.restaurant.name,
        user=order.customer.user,
        link=f"/orders/{order.number}",
        key=f"order:{order.pk}:{order.status}",
    )


@transaction.atomic
def change_status(order: Order, status: str, user=None):
    """Move an order along by hand. Cancelling has its own function."""
    _lock(order)
    if order.status == Order.Status.CANCELLED:
        raise ValidationError({"detail": "This order is cancelled"})
    if order.locked and order.status == Order.Status.COMPLETED and status != order.status:
        raise ValidationError({"detail": LOCKED})
    order.status = status
    if status == Order.Status.COMPLETED:
        order.completed_at = order.completed_at or timezone.now()
    order.save(update_fields=["status", "completed_at", "updated_at"])
    if status not in (Order.Status.PENDING, Order.Status.CONFIRMED):
        # Cooking has started, even if nobody sent a ticket to the kitchen.
        consume_order_stock(order, user)
    if status == Order.Status.COMPLETED:
        maybe_earn_loyalty(order)
        # Mark linked delivery job delivered when order completes
        from apps.delivery.models import DeliveryJob

        DeliveryJob.objects.filter(order=order).update(status=DeliveryJob.Status.DELIVERED)
    _publish_order(order)
    tell_customer(order)
    return order


# A kitchen screen may move an order forward to here, never back from a later state.
_KITCHEN_CAN_UPDATE = (
    Order.Status.PENDING,
    Order.Status.CONFIRMED,
    Order.Status.PREPARING,
    Order.Status.READY,
)


def _follow_tickets(order: Order):
    """Set the order's status from all its tickets. It is ready only when every dish is."""
    Stage = KitchenTicket.Stage
    stages = list(order.tickets.values_list("stage", flat=True))
    if not stages or order.status not in _KITCHEN_CAN_UPDATE:
        return
    if all(stage == Stage.COMPLETED for stage in stages) and order.order_type == Order.Type.DINE_IN:
        status = Order.Status.SERVED
    elif all(stage in (Stage.READY, Stage.COMPLETED) for stage in stages):
        status = Order.Status.READY
    elif any(stage != Stage.NEW for stage in stages):
        status = Order.Status.PREPARING
    else:
        return
    if status != order.status:
        order.status = status
        order.save(update_fields=["status", "updated_at"])
        tell_customer(order)


def _follow_lines(ticket: KitchenTicket):
    """Each bill line says whether the kitchen finished it. A combo is ready when all its parts are."""
    waiting = KitchenTicketItem.objects.filter(ticket__order_id=ticket.order_id).exclude(stage=KitchenTicketItem.Stage.READY)
    mine = OrderItem.objects.filter(kitchenticketitem__ticket=ticket)
    still = mine.filter(pk__in=waiting.values("order_item_id")).values_list("pk", flat=True)
    still = list(still)
    OrderItem.objects.filter(pk__in=still).update(kitchen_status="queued")
    done = [pk for pk in mine.values_list("pk", flat=True) if pk not in still]
    OrderItem.objects.filter(pk__in=done).update(kitchen_status="ready")


def _open_for_kitchen(ticket: KitchenTicket) -> Order:
    order = ticket.order
    _lock(order)
    ticket.refresh_from_db(fields=["stage"])
    if order.status == Order.Status.CANCELLED:
        raise ValidationError({"detail": "This order was cancelled. Do not prepare it."})
    return order


def _ticket_moved(ticket: KitchenTicket, order: Order):
    _follow_lines(ticket)
    _follow_tickets(order)
    getattr(ticket, "_prefetched_objects_cache", {}).clear()
    publish_on_commit(
        f"kitchen_{ticket.restaurant_id}", "kitchen.updated", {"id": str(ticket.id), "stage": ticket.stage}
    )
    _publish_order(order)


@transaction.atomic
def advance_ticket(ticket: KitchenTicket, stage: str):
    """Move a whole ticket. Ready or completed finishes every dish on it."""
    Stage = KitchenTicket.Stage
    if stage not in Stage.values:
        raise ValidationError({"stage": "Invalid stage"})
    order = _open_for_kitchen(ticket)
    was_done = ticket.stage in (Stage.READY, Stage.COMPLETED)
    ticket.stage = stage
    ticket.save(update_fields=["stage", "updated_at"])
    if stage in (Stage.READY, Stage.COMPLETED):
        ticket.lines.update(stage=KitchenTicketItem.Stage.READY)
    elif was_done:
        ticket.lines.update(stage=KitchenTicketItem.Stage.QUEUED)
    _ticket_moved(ticket, order)
    return ticket


def settle_ticket(ticket: KitchenTicket):
    """Work out a ticket's stage from its dishes. The last one ready makes the ticket ready."""
    Stage = KitchenTicket.Stage
    stages = list(ticket.lines.values_list("stage", flat=True))
    if ticket.stage == Stage.COMPLETED or not stages:
        return
    if all(stage == KitchenTicketItem.Stage.READY for stage in stages):
        stage = Stage.READY
    elif ticket.stage == Stage.READY or KitchenTicketItem.Stage.READY in stages:
        stage = Stage.PREPARING
    else:
        return
    if stage != ticket.stage:
        ticket.stage = stage
        ticket.save(update_fields=["stage", "updated_at"])


@transaction.atomic
def mark_dish(ticket: KitchenTicket, line_id, ready: bool) -> KitchenTicketItem:
    """One dish is ready, or was marked by mistake. The other dishes stay as they are."""
    order = _open_for_kitchen(ticket)
    line = ticket.lines.filter(pk=line_id).first()
    if line is None:
        raise ValidationError({"detail": "This dish is no longer on the ticket"})
    if ticket.stage == KitchenTicket.Stage.COMPLETED:
        raise ValidationError({"detail": "This ticket is already completed"})
    if ticket.stage == KitchenTicket.Stage.READY:
        # Tickets made ready before dishes were marked one by one have no marks yet.
        ticket.lines.update(stage=KitchenTicketItem.Stage.READY)
    line.stage = KitchenTicketItem.Stage.READY if ready else KitchenTicketItem.Stage.QUEUED
    line.save(update_fields=["stage", "updated_at"])
    settle_ticket(ticket)
    _ticket_moved(ticket, order)
    return line
