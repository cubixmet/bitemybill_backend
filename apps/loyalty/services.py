"""Points and rewards. Every change to a balance goes through `_move`, so the ledger always adds up."""

from decimal import ROUND_FLOOR, Decimal

from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.customers.models import RestaurantCustomer
from apps.loyalty.models import LoyaltyEarnRule, LoyaltyLedger, LoyaltyProgram, Reward, RewardRedemption

ZERO = Decimal("0")


def plain(number) -> str:
    """30.00 as 30, and 12.50 as 12.5."""
    return f"{Decimal(number).normalize():f}"


Kind = LoyaltyLedger.Kind
Status = RewardRedemption.Status


def _lock(customer):
    """Two screens may spend the same points at once, so wait for the row and read it again."""
    RestaurantCustomer.objects.select_for_update(no_key=True).get(pk=customer.pk)
    customer.refresh_from_db(fields=["points_balance"])


def _move(customer, kind, points, *, reference="", note=""):
    customer.points_balance += points
    customer.save(update_fields=["points_balance", "updated_at"])
    return LoyaltyLedger.objects.create(
        restaurant_id=customer.restaurant_id,
        customer=customer,
        kind=kind,
        points=points,
        balance_after=customer.points_balance,
        reference=reference,
        note=note[:255],
    )


def points_for_order(order) -> Decimal:
    """Points for the amount paid, times the best campaign, plus bonuses for dishes and categories."""
    program = LoyaltyProgram.objects.filter(restaurant=order.restaurant, is_active=True).first()
    if not program:
        return ZERO
    points = ZERO
    if program.amount_step:
        # ₹150 at 1 point for each ₹100 is 1 point, not 2.
        points = (order.amount_due / program.amount_step).to_integral_value(ROUND_FLOOR) * program.points_per_amount
    Rule = LoyaltyEarnRule.Kind
    rules = list(program.rules.filter(is_active=True))
    points *= max((r.multiplier for r in rules if r.kind == Rule.CAMPAIGN), default=Decimal("1"))
    if any(r.kind in (Rule.MENU_ITEM, Rule.CATEGORY) for r in rules):
        for line in order.items.select_related("menu_item").prefetch_related("menu_item__categories"):
            if line.menu_item is None:
                continue
            groups = {line.menu_item.category_id, *(c.pk for c in line.menu_item.categories.all())}
            for rule in rules:
                if (rule.kind == Rule.MENU_ITEM and rule.menu_item_id == line.menu_item_id) or (
                    rule.kind == Rule.CATEGORY and rule.category_id and rule.category_id in groups
                ):
                    points += rule.points * line.quantity
    if order.amount_due > 0:
        points += sum((r.points for r in rules if r.kind == Rule.ORDER_AMOUNT), ZERO)
    return points.to_integral_value(ROUND_FLOOR)


@transaction.atomic
def earn_for_order(order):
    """Give the points of an order, once."""
    _lock(order.customer)
    if LoyaltyLedger.objects.filter(customer=order.customer, kind=Kind.EARNED, reference=str(order.id)).exists():
        return None
    points = points_for_order(order)
    if points <= 0:
        return None
    return _move(order.customer, Kind.EARNED, points, reference=str(order.id), note=f"Order {order.number}")


@transaction.atomic
def correct_points(order):
    """The bill changed after its points were given, so give or take the difference."""
    if order.customer_id is None:
        return None
    _lock(order.customer)
    given = LoyaltyLedger.objects.filter(customer=order.customer, kind=Kind.EARNED, reference=str(order.id))
    earned = given.aggregate(s=Sum("points"))["s"]
    if earned is None:
        return None
    # Points already spent are not taken back below zero.
    change = max(points_for_order(order) - earned, -order.customer.points_balance)
    if not change:
        return None
    return _move(order.customer, Kind.EARNED, change, reference=str(order.id), note=f"Order {order.number} changed")


def _why_not(reward, *, now, used) -> str:
    if not reward.is_active or (reward.expires_at and reward.expires_at <= now):
        return "This reward has ended"
    if reward.usage_limit and used >= reward.usage_limit:
        return "This customer has already had this reward as many times as allowed"
    return ""


@transaction.atomic
def redeem_reward(*, customer, reward) -> RewardRedemption:
    """Spend points on a reward. An order uses it later, or at once."""
    _lock(customer)
    used = RewardRedemption.objects.filter(customer=customer, reward=reward).exclude(status=Status.RETURNED).count()
    problem = _why_not(reward, now=timezone.now(), used=used)
    if problem:
        raise ValidationError({"detail": problem})
    if customer.points_balance < reward.points_cost:
        raise ValidationError({"detail": f"{reward.title} needs {plain(reward.points_cost)} points"})
    _move(customer, Kind.REDEEMED, -reward.points_cost, reference=str(reward.id), note=reward.title)
    return RewardRedemption.objects.create(
        restaurant_id=customer.restaurant_id, customer=customer, reward=reward, points_spent=reward.points_cost
    )


def reward_value(reward, *, order_type, subtotal, prices) -> tuple[Decimal, str]:
    """What the reward takes off a bill, or why it cannot be used. `prices` is {dish id: price}."""
    if reward.eligible_order_types and order_type not in reward.eligible_order_types:
        return ZERO, "This reward is not for this type of order"
    if subtotal < reward.min_order:
        return ZERO, f"This reward needs an order of ₹{plain(reward.min_order)} or more"
    if reward.kind == Reward.Kind.FREE_ITEM:
        if reward.menu_item_id not in prices:
            name = reward.menu_item.name if reward.menu_item else "the free dish"
            return ZERO, f"Add {name} to the order to have it free"
        return prices[reward.menu_item_id], ""
    value = reward.discount_amount
    if reward.discount_kind == Reward.DiscountKind.PERCENT:
        value = (subtotal * value / 100).quantize(Decimal("0.01"))
        if reward.max_discount:
            value = min(value, reward.max_discount)
    return min(value, subtotal), ""


@transaction.atomic
def use_reward(order, reward) -> Decimal:
    """Use a reward on a new order. Takes one the customer already holds, or spends the points now."""
    if order.customer_id is None:
        raise ValidationError({"reward": "Choose the customer first"})
    prices = {}
    for line in order.items.all():
        prices[line.menu_item_id] = min(line.unit_price, prices.get(line.menu_item_id, line.unit_price))
    value, problem = reward_value(reward, order_type=order.order_type, subtotal=order.subtotal, prices=prices)
    if problem:
        raise ValidationError({"reward": problem})
    value = min(value, order.subtotal - order.discount)
    if value <= 0:
        raise ValidationError({"reward": "This reward takes nothing more off the bill"})
    _lock(order.customer)
    held = RewardRedemption.objects.filter(customer=order.customer, reward=reward, status=Status.AVAILABLE)
    redemption = held.order_by("created_at").first() or redeem_reward(customer=order.customer, reward=reward)
    redemption.order, redemption.amount, redemption.status = order, value, Status.APPLIED
    redemption.save(update_fields=["order", "amount", "status", "updated_at"])
    return value


@transaction.atomic
def undo_order(order):
    """A cancelled order gives back the points spent on it and takes back the points it earned."""
    if order.customer_id is None:
        return
    _lock(order.customer)
    for redemption in RewardRedemption.objects.filter(order=order, status=Status.APPLIED).select_related("customer"):
        _move(order.customer, Kind.ADJUSTED, redemption.points_spent, reference=str(order.id), note=f"Order {order.number} cancelled")
        redemption.status = Status.RETURNED
        redemption.save(update_fields=["status", "updated_at"])
    entries = LoyaltyLedger.objects.filter(customer=order.customer, reference=str(order.id))
    earned = entries.filter(kind=Kind.EARNED).aggregate(s=Sum("points"))["s"] or ZERO
    taken = entries.filter(kind=Kind.ADJUSTED, points__lt=0).exists()
    if not taken and (points := min(earned, order.customer.points_balance)) > 0:
        _move(order.customer, Kind.ADJUSTED, -points, reference=str(order.id), note=f"Order {order.number} cancelled")


def options(customer) -> list[dict]:
    """The rewards a customer holds or can have now, with the reason when they cannot."""
    used, held = {}, {}
    for row in (
        RewardRedemption.objects.filter(customer=customer)
        .exclude(status=Status.RETURNED)
        .order_by()
        .values("reward", "status")
        .annotate(n=Count("id"))
    ):
        used[row["reward"]] = used.get(row["reward"], 0) + row["n"]
        if row["status"] == Status.AVAILABLE:
            held[row["reward"]] = row["n"]
    rows, now = [], timezone.now()
    rewards = Reward.objects.filter(restaurant_id=customer.restaurant_id).select_related("menu_item")
    for reward in rewards.order_by("points_cost"):
        ready = held.get(reward.pk, 0)
        problem = "" if ready else _why_not(reward, now=now, used=used.get(reward.pk, 0))
        if problem == "This reward has ended":
            continue
        short = reward.points_cost - customer.points_balance
        if not ready and not problem and short > 0:
            problem = f"{plain(short)} more points needed"
        rows.append({**card(reward), "held": ready, "problem": problem})
    return rows


def card(reward) -> dict:
    """A reward as customers, partner sites and the till see it."""
    return {
        "id": str(reward.pk),
        "title": reward.title,
        "kind": reward.kind,
        "points_cost": reward.points_cost,
        "min_order": reward.min_order,
        "discount_kind": reward.discount_kind,
        "discount_amount": reward.discount_amount,
        "max_discount": reward.max_discount,
        "menu_item": str(reward.menu_item_id) if reward.menu_item_id else None,
        "menu_item_name": reward.menu_item.name if reward.menu_item else "",
        "eligible_order_types": reward.eligible_order_types,
        "usage_limit": reward.usage_limit,
        "expires_at": reward.expires_at,
    }


def catalogue(restaurant) -> dict:
    """The programme, its rules and its rewards, for the customer app and partner sites."""
    program = LoyaltyProgram.objects.filter(restaurant=restaurant, is_active=True).first()
    now = timezone.now()
    return {
        "program": program
        and {
            "id": str(program.pk),
            "name": program.name,
            "points_per_amount": program.points_per_amount,
            "amount_step": program.amount_step,
        },
        "rules": list(program.rules.filter(is_active=True).values("id", "kind", "label", "points", "multiplier", "menu_item", "category"))
        if program
        else [],
        "rewards": [
            card(reward)
            for reward in Reward.objects.filter(restaurant=restaurant, is_active=True)
            .select_related("menu_item")
            .order_by("points_cost")
            if not _why_not(reward, now=now, used=0)
        ],
    }
