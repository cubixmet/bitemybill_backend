"""Food paid for ahead.

Money received for a subscription is owed to the customer as food, so it is a liability and
not a sale. The sale happens when a meal is served: that is an ordinary order, with a
kitchen ticket, stock and GST, paid from the subscription instead of in cash. Every use is
therefore an `OrderPayment`, and there is no second list of meals to disagree with it.
"""

import uuid
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal

from django.db import transaction
from django.db.models import Case, F, IntegerField, OuterRef, Q, Subquery, Sum, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.accounting import books
from apps.accounting.forms import already_saved, money_fields, row, statement
from apps.expenses.bills import add_months
from apps.meal_plans.models import MealPause, MealPayment, MealPlan, MealSubscription
from apps.orders.models import Order, OrderPayment

ZERO = Decimal("0")
PAISA = Decimal("0.01")
METHOD = "Subscription"


def last_day(plan: MealPlan, start: date) -> date:
    if plan.period == MealPlan.Period.MONTHLY:
        return add_months(start, 1) - timedelta(days=1)
    days = {MealPlan.Period.DAILY: 1, MealPlan.Period.WEEKLY: 7}.get(plan.period) or plan.days
    return start + timedelta(days=days - 1)


def lock(subscription) -> MealSubscription:
    return MealSubscription.objects.select_for_update(no_key=True, of=("self",)).get(pk=subscription.pk)


def _uses(subscription):
    return OrderPayment.objects.filter(subscription=subscription)


def refresh(subscription):
    """Work out the figures again from the payments and the meals."""
    paid = {r["kind"]: r["s"] for r in subscription.payments.order_by().values("kind").annotate(s=Sum("amount"))}
    used = {
        r["kind"]: r
        for r in _uses(subscription).order_by().values("kind").annotate(s=Sum("amount"), n=Sum("meals"))
    }
    blank = {"s": ZERO, "n": 0}
    out, back = used.get("payment", blank), used.get("refund", blank)
    subscription.amount_paid = paid.get("payment", ZERO) - paid.get("refund", ZERO)
    subscription.amount_used = out["s"] - back["s"]
    subscription.meals_used = out["n"] - back["n"]
    subscription.save(update_fields=["amount_paid", "amount_used", "meals_used", "updated_at"])


@transaction.atomic
def start(*, restaurant, customer, plan, data, user=None, renewed_from=None) -> MealSubscription:
    """Give a customer a plan, with the first payment if there is one."""
    from apps.restaurants.models import Restaurant

    if data.get("request_id"):
        Restaurant.objects.select_for_update(no_key=True).get(pk=restaurant.pk)
        earlier = already_saved(MealSubscription, restaurant, data["request_id"], customer_id=customer.pk)
        if earlier:
            return earlier
    if not plan.is_active or plan.deleted_at:
        raise ValueError(f"{plan.name} is no longer offered")
    begins = data.get("start_on") or timezone.localdate()
    order_type = data.get("order_type") or plan.order_type
    address = (data.get("delivery_address") or "").strip()
    if order_type == Order.Type.DELIVERY and not address:
        raise ValueError("Enter the delivery address")
    subscription = MealSubscription.objects.create(
        restaurant=restaurant,
        created_by=user,
        customer=customer,
        plan=plan,
        renewed_from=renewed_from,
        plan_name=plan.name,
        basis=plan.basis,
        price=data.get("price") or plan.price,
        meals=plan.meals if plan.basis == MealPlan.Basis.MEALS else None,
        meals_per_day=plan.meals_per_day,
        order_type=order_type,
        delivery_address=address,
        note=data.get("note") or "",
        start_on=begins,
        end_on=last_day(plan, begins),
        request_id=data.get("request_id"),
    )
    if data.get("payment"):
        receive(subscription, data["payment"], user=user)
        subscription.refresh_from_db()
    return subscription


@transaction.atomic
def renew(subscription, data, *, user=None) -> MealSubscription:
    """A new subscription that follows on from this one, at today's plan and price."""
    subscription = lock(subscription)
    after = getattr(subscription, "renewed_as", None)
    if after:
        if data.get("request_id") and after.request_id == data["request_id"]:
            return after
        raise ValueError("This subscription was already renewed")
    today = timezone.localdate()
    running = not subscription.closed_at and subscription.status != "used_up"
    follows = max(today, subscription.end_on + timedelta(days=1)) if running else today
    same = {name: getattr(subscription, name) for name in ("order_type", "delivery_address", "note")}
    return start(
        restaurant=subscription.restaurant,
        customer=subscription.customer,
        plan=subscription.plan,
        data={**same, "start_on": follows, **{k: v for k, v in data.items() if v is not None}},
        user=user,
        renewed_from=subscription,
    )


# --- money ---------------------------------------------------------------------------------------


@transaction.atomic
def receive(subscription, data, *, user=None) -> MealPayment:
    subscription = lock(subscription)
    earlier = already_saved(MealPayment, subscription.restaurant, data.get("request_id"), subscription_id=subscription.pk)
    if earlier:
        return earlier
    if subscription.closed_at:
        raise ValueError("This subscription is closed")
    if data["amount"] > subscription.to_collect:
        raise ValueError(f"Only ₹{subscription.to_collect} is left to pay on this subscription")
    return _money(subscription, MealPayment.Kind.PAYMENT, data, user)


def _money(subscription, kind, data, user) -> MealPayment:
    payment = MealPayment.objects.create(
        subscription=subscription, kind=kind, amount=data["amount"], **money_fields(subscription.restaurant, data, user)
    )
    refresh(subscription)
    books.post("mealpayment", payment, user)
    return payment


@transaction.atomic
def undo_payment(payment: MealPayment, *, user=None):
    subscription = lock(payment.subscription)
    if payment.kind == MealPayment.Kind.PAYMENT and payment.amount > subscription.balance:
        raise ValueError("Some of this money was already used for meals or given back")
    if payment.kind == MealPayment.Kind.REFUND and subscription.closed_at:
        raise ValueError("Open the subscription again first")
    books.unpost("mealpayment", payment, user)
    payment.delete()
    refresh(subscription)


@transaction.atomic
def close(subscription, *, refund=None, reason="", user=None) -> MealSubscription:
    """End it. `refund` goes back to the customer, and any other unused money is income."""
    subscription = lock(subscription)
    if refund and already_saved(
        MealPayment, subscription.restaurant, refund.get("request_id"), subscription_id=subscription.pk
    ):
        return subscription
    if subscription.closed_at and not subscription.balance:
        raise ValueError("This subscription is already closed")
    if refund:
        if refund["amount"] > subscription.balance:
            raise ValueError(f"Only ₹{subscription.balance} is unused")
        _money(subscription, MealPayment.Kind.REFUND, refund, user)
    subscription.amount_kept += subscription.balance
    subscription.closed_at = timezone.now()
    subscription.closed_reason = reason[:255]
    subscription.save(update_fields=["amount_kept", "closed_at", "closed_reason", "updated_at"])
    books.post("mealsubscription", subscription, user)
    return subscription


@transaction.atomic
def reopen(subscription, *, user=None) -> MealSubscription:
    """Closed by mistake. Money that was kept is the customer's again."""
    subscription = lock(subscription)
    if not subscription.closed_at:
        raise ValueError("This subscription is not closed")
    subscription.amount_kept = ZERO
    subscription.closed_at, subscription.closed_reason = None, ""
    subscription.save(update_fields=["amount_kept", "closed_at", "closed_reason", "updated_at"])
    books.post("mealsubscription", subscription, user)
    return subscription


# --- days away -----------------------------------------------------------------------------------


@transaction.atomic
def pause(subscription, *, start_on=None, end_on=None, user=None) -> MealSubscription:
    subscription = lock(subscription)
    start_on = start_on or timezone.localdate()
    if subscription.closed_at:
        raise ValueError("This subscription is closed")
    if end_on and end_on < start_on:
        raise ValueError("The last day away is before the first")
    if not subscription.start_on <= start_on <= subscription.end_on:
        raise ValueError("Choose a day inside the subscription")
    clash = subscription.pauses.filter(Q(end_on__isnull=True) | Q(end_on__gte=start_on))
    if end_on:
        clash = clash.filter(start_on__lte=end_on)
    if clash.exists():
        raise ValueError("It is already paused on some of those days")
    away = MealPause(restaurant=subscription.restaurant, created_by=user, subscription=subscription, start_on=start_on)
    _set_pause_end(subscription, away, end_on)
    return subscription


def _set_pause_end(subscription, away, end_on):
    days = (end_on - away.start_on).days + 1 if end_on else 0
    subscription.end_on += timedelta(days=days - away.days_added)
    subscription.save(update_fields=["end_on", "updated_at"])
    away.end_on, away.days_added = end_on, days
    away.save()


@transaction.atomic
def resume(subscription) -> MealSubscription:
    """The customer is back today."""
    subscription = lock(subscription)
    away = subscription.pause_now
    if away is None:
        raise ValueError("This subscription is not paused")
    yesterday = timezone.localdate() - timedelta(days=1)
    if away.start_on > yesterday:
        subscription.end_on -= timedelta(days=away.days_added)
        subscription.save(update_fields=["end_on", "updated_at"])
        away.delete()
    else:
        _set_pause_end(subscription, away, yesterday)
    return subscription


# --- using it ------------------------------------------------------------------------------------


def _check_usable(subscription):
    problem = {
        "closed": "This subscription is closed",
        "used_up": "Nothing is left on this subscription. Renew it first",
        "expired": f"This subscription ended on {subscription.end_on:%d %b %Y}. Extend or renew it first",
        "paused": "This subscription is paused. Resume it first",
        "upcoming": f"This subscription starts on {subscription.start_on:%d %b %Y}",
    }.get(subscription.status)
    if problem:
        raise ValueError(problem)


def meal_value(subscription, meals: int) -> Decimal:
    """Share the unused price over the meals left, so the last meal takes the odd paise."""
    left = subscription.price - subscription.amount_used
    if meals == subscription.meals_left:
        return left
    return (left * meals / subscription.meals_left).quantize(PAISA, ROUND_HALF_UP)


def meals_on(subscription, day: date) -> int:
    used = _uses(subscription).filter(order__placed_at__date=day).order_by().values("kind").annotate(n=Sum("meals"))
    used = {r["kind"]: r["n"] for r in used}
    return used.get("payment", 0) - used.get("refund", 0)


def with_meals_today(subscriptions):
    """Adds `meals_today`, without a query for each row."""
    count = Sum(Case(When(kind=OrderPayment.Kind.REFUND, then=-F("meals")), default=F("meals"), output_field=IntegerField()))
    today = OrderPayment.objects.filter(subscription=OuterRef("pk"), order__placed_at__date=timezone.localdate())
    today = today.order_by().values("subscription").annotate(n=count).values("n")
    return subscriptions.annotate(meals_today=Coalesce(Subquery(today, output_field=IntegerField()), 0))


def share_price(prices, total: Decimal):
    """Unit prices that add up to `total`, in proportion to the menu. `prices` is [(price, quantity)].

    Returns the prices and the paise left over, which happens only when nothing is sold singly.
    """
    menu = sum((price * quantity for price, quantity in prices), ZERO)
    order = sorted(range(len(prices)), key=lambda i: (prices[i][1] == 1, prices[i][0]))  # a single item is last
    shared, left = [ZERO] * len(prices), total
    for step, index in enumerate(order):
        price, quantity = prices[index]
        if step == len(order) - 1:
            unit = (left / quantity).quantize(PAISA, ROUND_UP)
        else:
            part = price / menu if menu else Decimal(1) / sum(q for _, q in prices)
            unit = (total * part).quantize(PAISA, ROUND_HALF_UP)
        shared[index] = unit
        left -= unit * quantity
    return shared, -left


@transaction.atomic
def serve(subscription, *, meals=1, dishes=None, extra=False, note="", request_id=None, user=None) -> Order:
    """Serve a meal: make the order, pay it from the subscription and tell the kitchen.

    `dishes` is [{"menu_item": id, "quantity"}] for one meal. Left out, it is what the plan says.
    """
    from apps.orders.services import collect_payment, create_order, send_kot

    subscription = lock(subscription)
    if request_id:
        earlier = Order.objects.filter(restaurant=subscription.restaurant, request_id=request_id).first()
        if earlier:
            return earlier
    if subscription.basis != MealPlan.Basis.MEALS:
        raise ValueError("This plan is a rupee balance. Use it to pay a bill in the POS")
    _check_usable(subscription)
    if meals > subscription.meals_left:
        raise ValueError(f"Only {subscription.meals_left} meals are left")
    had = meals_on(subscription, timezone.localdate())
    if not extra and had + meals > subscription.meals_per_day:
        raise ValueError(f"{subscription.customer.name} already had {had} of {subscription.meals_per_day} meals today")
    value = meal_value(subscription, meals)
    if value > subscription.balance:
        raise ValueError(f"Collect a payment first. Only ₹{subscription.balance} is left of what was paid")
    if not dishes:
        dishes = [{"menu_item": d.menu_item_id, "quantity": d.quantity} for d in subscription.plan.dishes.all()]
    if not dishes:
        raise ValueError("Choose what to serve")
    customer = subscription.customer
    order = create_order(
        restaurant=subscription.restaurant,
        user=user,
        data={
            "order_type": subscription.order_type,
            "customer": customer.pk,
            "customer_name": customer.name,
            "customer_phone": customer.phone,
            "delivery_address": subscription.delivery_address,
            "notes": " · ".join(filter(None, [f"{subscription.plan_name} plan", subscription.note, note]))[:255],
            "request_id": request_id,
            "items": [{**dish, "quantity": dish["quantity"] * meals} for dish in dishes],
        },
        agreed_total=value,
    )
    collect_payment(order, user=user, payments=[{"subscription": subscription, "amount": value, "meals": meals}])
    send_kot(order, user)
    order.refresh_from_db()
    return order


def serve_many(subscriptions, *, request_id=None, user=None) -> list[dict]:
    """Serve one meal to each. One that cannot be served does not stop the others."""
    from rest_framework.exceptions import ValidationError

    results = []
    for subscription in subscriptions:
        result = {"id": str(subscription.pk), "customer": subscription.customer.name}
        try:
            own_id = uuid.uuid5(request_id, str(subscription.pk)) if request_id else None
            order = serve(subscription, request_id=own_id, user=user)
            results.append({**result, "order": str(order.pk), "number": order.number})
        except ValidationError as exc:
            detail = exc.detail
            while isinstance(detail, (dict, list)):
                detail = next(iter(detail.values())) if isinstance(detail, dict) else detail[0]
            results.append({**result, "problem": str(detail)})
        except ValueError as exc:
            results.append({**result, "problem": str(exc)})
    return results


def take(subscription, order, line) -> MealSubscription:
    """Check that a bill may be paid from this subscription. Called while its payment is saved."""
    subscription = lock(subscription)
    if order.customer_id and order.customer_id != subscription.customer_id:
        raise ValueError(f"This subscription belongs to {subscription.customer.name}")
    _check_usable(subscription)
    if subscription.basis == MealPlan.Basis.MEALS and not line.get("meals"):
        raise ValueError("This plan is a number of meals. Serve them from Food subscriptions")
    if line["amount"] > subscription.balance:
        raise ValueError(f"Only ₹{subscription.balance} is left on this subscription")
    return subscription


def paid_from(order) -> dict:
    """What an order has taken from each subscription: {subscription id: (amount, meals)}."""
    taken = {}
    for payment in order.payments.filter(subscription__isnull=False):
        sign = -1 if payment.kind == OrderPayment.Kind.REFUND else 1
        amount, meals = taken.get(payment.subscription_id, (ZERO, 0))
        taken[payment.subscription_id] = (amount + sign * payment.amount, meals + sign * payment.meals)
    return {key: (amount, max(meals, 0)) for key, (amount, meals) in taken.items() if amount > 0}


# --- reports -------------------------------------------------------------------------------------


def unused_money(restaurant) -> Decimal:
    """What the shop still owes in food."""
    total = MealSubscription.objects.filter(restaurant=restaurant).aggregate(
        s=Sum(F("amount_paid") - F("amount_used") - F("amount_kept"))
    )["s"]
    return total or ZERO


def history(subscription, start=None, end=None) -> dict:
    """Money in and meals out, with what is left after each."""
    rows = []
    for payment in subscription.payments.all():
        back = payment.kind == MealPayment.Kind.REFUND
        text = f"{'Given back' if back else 'Paid'} · {payment.method}"
        amounts = {"taken": payment.amount} if back else {"added": payment.amount}
        rows.append(
            row(payment.paid_on, payment.created_at, text, reference=payment.reference, payment=str(payment.id), **amounts)
        )
    for use in _uses(subscription).select_related("order").prefetch_related("order__items"):
        back = use.kind == OrderPayment.Kind.REFUND
        food = ", ".join(item.name for item in use.order.items.all())
        meals = f"{use.meals} meal{'' if use.meals == 1 else 's'} · " if use.meals else ""
        text = f"{'Returned · ' if back else ''}{meals}{use.order.number} · {food}"
        amounts = {"added": use.amount} if back else {"taken": use.amount}
        rows.append(row(use.paid_on, use.created_at, text, order=str(use.order_id), **amounts))
    if subscription.amount_kept:
        closed = subscription.closed_at
        rows.append(row(timezone.localdate(closed), closed, "Closed · unused money kept", taken=subscription.amount_kept))
    days = [r["date"] for r in rows] or [subscription.start_on]
    return statement(rows, start or min(days), end or max(days))


def summary(restaurant) -> dict:
    today = timezone.localdate()
    mine = MealSubscription.objects.filter(restaurant=restaurant)
    live = [s for s in mine.filter(closed_at__isnull=True).prefetch_related("pauses")]
    month = MealPayment.objects.filter(restaurant=restaurant, paid_on__gte=today.replace(day=1))
    received = {r["kind"]: r["s"] for r in month.order_by().values("kind").annotate(s=Sum("amount"))}
    return {
        "active": sum(s.status == "active" for s in live),
        "paused": sum(s.status == "paused" for s in live),
        "ending_soon": sum(s.status == "active" and s.end_on <= today + timedelta(days=7) for s in live),
        "ended_with_money": sum(s.status in ("expired", "used_up") and s.balance > 0 for s in live),
        "to_collect": sum((s.to_collect for s in live if s.status != "expired"), ZERO),
        "unused_money": unused_money(restaurant),
        "received_this_month": received.get("payment", ZERO) - received.get("refund", ZERO),
    }
