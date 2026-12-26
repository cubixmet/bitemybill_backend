"""What a restaurant owes for its modules. The same rules as Cubosites' wallet.

* A module is charged for each day it was on at any moment: its monthly price ÷ 30.
  A full month never costs more than the monthly price, also when it has 31 days.
* GST, once Cubixmet is registered, is added on top as a line of its own.
* After a month ends, one bill for it is paid from the wallet. If the balance does not cover the whole
  bill, it stays due and is paid by the next money added, oldest bill first.
"""

import logging
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Max, Sum
from django.utils import timezone

from apps.billing.models import ModuleDay, RestaurantModule, UsageLine, UsageTransaction, Wallet, WalletTransaction
from apps.restaurants.models import Restaurant

log = logging.getLogger(__name__)
DAYS = 30
ONE_DAY = timezone.timedelta(days=1)
# How far back missed days are filled in, for when the server was down.
CATCH_UP = timezone.timedelta(days=7)
UNPAID = (UsageTransaction.Status.UNPAID, UsageTransaction.Status.PARTIALLY_PAID)


def money(value) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def with_tax(amount) -> Decimal:
    return money(amount) + tax_on(amount)


def tax_on(amount) -> Decimal:
    return money(money(amount) * settings.BILLING_GST_PERCENT / 100)


def lock_wallet(restaurant) -> Wallet:
    """Call inside a transaction. Everything that moves money waits here for its turn."""
    Wallet.objects.get_or_create(restaurant=restaurant, defaults={"billing_from": timezone.localdate()})
    return Wallet.objects.select_for_update().get(restaurant=restaurant)


@transaction.atomic
def note_days(restaurant, today=None):
    """Remember which modules are on today, and on days nobody noted. Call it before and after a switch."""
    today = today or timezone.localdate()
    wallet = lock_wallet(restaurant)
    if wallet.billing_from is None:
        wallet.billing_from = today
        wallet.save(update_fields=["billing_from", "updated_at"])
    noted = dict(ModuleDay.objects.filter(restaurant=restaurant).values_list("module").annotate(last=Max("date")))
    rows = []
    for link in RestaurantModule.objects.filter(restaurant=restaurant, enabled=True).select_related("module"):
        if link.module.monthly_price <= 0:
            continue
        last = noted.get(link.module_id)
        day = last + ONE_DAY if last else timezone.localdate(link.enabled_at)
        day = max(day, wallet.billing_from, today - CATCH_UP)
        while day <= today:
            rows.append(ModuleDay(restaurant=restaurant, module=link.module, date=day, monthly_price=link.module.monthly_price))
            day += ONE_DAY
    ModuleDay.objects.bulk_create(rows, ignore_conflicts=True)


def bill(restaurant, start, end) -> dict:
    """The charges from `start` to `end`, both included, inside one month."""
    lines = []
    days = ModuleDay.objects.filter(restaurant=restaurant, date__gte=start, date__lte=end)
    for row in days.values("module_id", "module__code", "module__name").annotate(n=Count("id"), prices=Sum("monthly_price")).order_by("module__name"):
        amount = money(row["prices"] / max(DAYS, row["n"]))
        lines.append({"module_id": row["module_id"], "module": row["module__code"], "label": row["module__name"], "days": row["n"], "amount": amount})
    subtotal = sum((line["amount"] for line in lines), Decimal("0"))
    tax = tax_on(subtotal)
    return {"start": start, "end": end, "lines": lines, "subtotal": subtotal, "tax": tax, "total": subtotal + tax}


def month_start(day):
    return day.replace(day=1)


def next_month(day):
    return month_start(month_start(day) + timezone.timedelta(days=32))


@transaction.atomic
def close_months(restaurant, today=None):
    """Bill every finished month once, then pay what the wallet covers."""
    today = today or timezone.localdate()
    wallet = lock_wallet(restaurant)
    done = set(UsageTransaction.objects.filter(restaurant=restaurant).values_list("period_start", flat=True))
    start = month_start(wallet.billing_from or today)
    while start < month_start(today):
        end = next_month(start) - ONE_DAY
        found = bill(restaurant, start, end) if start not in done else None
        if found and found["total"] > 0:
            usage = UsageTransaction.objects.create(
                restaurant=restaurant, period=f"{start:%B %Y}", period_start=start, period_end=end,
                subtotal=found["subtotal"], tax=found["tax"], tax_percent=settings.BILLING_GST_PERCENT,
                total=found["total"], debited=0, outstanding=found["total"], balance_after=wallet.balance,
                status=UsageTransaction.Status.UNPAID,
            )  # fmt: skip
            UsageLine.objects.bulk_create(
                UsageLine(usage=usage, module_id=x["module_id"], label=x["label"], days=x["days"], amount=x["amount"])
                for x in found["lines"]
            )
        start = next_month(start)
    return settle(restaurant, wallet)


def settle(restaurant, wallet):
    """Pay unpaid bills from a locked wallet, oldest first and each in full, and set the account's state."""
    unpaid = list(UsageTransaction.objects.filter(restaurant=restaurant, status__in=UNPAID).order_by("created_at"))
    while unpaid and wallet.balance >= unpaid[0].outstanding:
        usage = unpaid.pop(0)
        paid = usage.outstanding
        wallet.balance -= paid
        usage.wallet_transaction = WalletTransaction.objects.create(
            wallet=wallet, restaurant=restaurant, entry_type=WalletTransaction.Type.USAGE_DEBIT, amount=-paid,
            balance_after=wallet.balance, description=f"{usage.period} module usage",
        )  # fmt: skip
        usage.debited += paid
        usage.outstanding = Decimal("0")
        usage.balance_after = wallet.balance
        usage.status = UsageTransaction.Status.PAID
        usage.save()
    wallet.save(update_fields=["balance", "updated_at"])

    states = Restaurant.AccountStatus
    restaurant.outstanding_amount = sum((u.outstanding for u in unpaid), Decimal("0"))
    restaurant.grace_months_used = len(unpaid)
    if len(unpaid) >= settings.GRACE_MONTHS:
        restaurant.account_status = states.SCHEDULED_FOR_DELETION
    else:
        restaurant.account_status = states.PAYMENT_DUE if unpaid else states.ACTIVE
    restaurant.save(update_fields=["outstanding_amount", "grace_months_used", "account_status", "updated_at"])
    return wallet


def forecast(restaurant, monthly, today=None) -> dict:
    """What this month has cost so far, what is really left, and how long that lasts."""
    today = today or timezone.localdate()
    wallet, _ = Wallet.objects.get_or_create(restaurant=restaurant, defaults={"billing_from": today})
    so_far = bill(restaurant, month_start(today), today)
    left = wallet.balance - so_far["total"] - restaurant.outstanding_amount
    daily = with_tax(monthly) / DAYS
    return {
        "balance": wallet.balance,
        "so_far": so_far,
        "left": left,
        "days_left": max(0, int(left / daily)) if daily else None,
        "next_bill": next_month(today),
    }


def charge_everyone(today=None) -> int:
    done = 0
    for restaurant in Restaurant.objects.filter(is_archived=False):
        try:
            note_days(restaurant, today)
            close_months(restaurant, today)
            done += 1
        except Exception:
            # One restaurant's trouble must not stop the others. The next day tries again.
            log.exception("Could not charge restaurant %s", restaurant.pk)
    return done
