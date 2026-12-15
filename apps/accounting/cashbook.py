"""The cashbook: every movement of cash, bank, UPI and card money.

It reads the journal, so it cannot disagree with the ledger or the balance sheet. Only
transfers, other income and owner's money are entered here. Everything else arrives from
orders, purchases, expenses and payroll.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.accounting.books import CASH, ZERO, BooksError, closed_through, money, settle, started_at
from apps.accounting.defaults import ensure_chart_of_accounts
from apps.accounting.models import Account, DayClosing, JournalEntry, JournalLine

CASH_DIFFERENCE = "6910"

SOURCE_NAMES = {
    "orderpayment": "Customer payment",
    "purchasepayment": "Supplier payment",
    "supplierpayment": "Supplier payment",
    "customerreceipt": "Customer credit received",
    "mealpayment": "Food subscription",
    "expense": "Expense",
    "billpayment": "Bill payment",
    "staffadvance": "Staff advance",
    "payrollpayment": "Staff pay",
    "day_closing": "Cash short or over",
    "opening": "Opening balance",
}

ENTRY_KINDS = {
    "transfer": "Transfer",
    "income": "Other income",
    "owner_in": "Owner put in",
    "owner_out": "Owner took out",
}
_OTHER_SIDE = {"income": "4400", "owner_in": "3100", "owner_out": "3400"}


def money_accounts(restaurant):
    ensure_chart_of_accounts(restaurant)
    return list(Account.objects.filter(restaurant=restaurant).exclude(payment_kind="").order_by("code"))


def _lines(accounts):
    return JournalLine.objects.filter(
        account__in=accounts, entry__status=JournalEntry.Status.POSTED
    )


def _sums(lines):
    rows = lines.values("account_id").annotate(received=Sum("debit"), paid=Sum("credit"))
    return {row["account_id"]: row for row in rows}


def _category(line, others):
    """What the money was for, in words an owner uses."""
    entry = line.entry
    if entry.source_type in SOURCE_NAMES:
        if entry.source_type == "orderpayment" and line.credit:
            return "Refund"
        return SOURCE_NAMES[entry.source_type]
    if entry.source_type == "cash_entry":
        return entry.memo.removeprefix("Reversed · ").split(" · ")[0]
    return others or "Journal"


def cashbook(restaurant, *, date_from, date_to, account=None, search="", limit=1000) -> dict:
    accounts = money_accounts(restaurant)
    before = _sums(_lines(accounts).filter(entry__date__lt=date_from))
    period = _lines(accounts).filter(entry__date__range=(date_from, date_to))
    during = _sums(period)
    unmatched = {
        row["account_id"]: row["net"]
        for row in _lines(accounts)
        .filter(entry__date__lte=date_to, matched_on__isnull=True)
        .values("account_id")
        .annotate(net=Sum("debit") - Sum("credit"))
    }
    summary = []
    for acc in accounts:
        earlier, now = before.get(acc.id, {}), during.get(acc.id, {})
        opening = (earlier.get("received") or ZERO) - (earlier.get("paid") or ZERO)
        received, paid = now.get("received") or ZERO, now.get("paid") or ZERO
        summary.append(
            {
                "id": str(acc.id),
                "name": acc.name,
                "kind": acc.payment_kind,
                "is_active": acc.is_active,
                "opening": opening,
                "received": received,
                "paid": paid,
                "closing": opening + received - paid,
                # Cash is checked by counting it, not against a statement.
                "unmatched": None if acc.payment_kind == "cash" else unmatched.get(acc.id, ZERO),
            }
        )

    rows = period.select_related("entry", "account").prefetch_related("entry__lines__account")
    if account:
        rows = rows.filter(account_id=account)
    if search:
        rows = rows.filter(Q(entry__memo__icontains=search) | Q(entry__number__icontains=search))
    rows = list(rows.order_by("entry__date", "entry__created_at", "created_at"))
    running = {
        row["id"]: row["opening"] for row in summary
    }
    by_category, out = {}, []
    for line in rows:
        key = str(line.account_id)
        running[key] += line.debit - line.credit
        others = [other.account for other in line.entry.lines.all() if not other.account.payment_kind]
        category = _category(line, ", ".join(dict.fromkeys(acc.name for acc in others)))
        totals = by_category.setdefault(category, {"name": category, "received": ZERO, "paid": ZERO})
        totals["received"] += line.debit
        totals["paid"] += line.credit
        entry = line.entry
        out.append(
            {
                "id": str(line.id),
                "entry_id": str(entry.id),
                "number": entry.number,
                "date": entry.date,
                "time": timezone.localtime(entry.created_at).strftime("%H:%M"),
                "account": key,
                "account_name": line.account.name,
                "category": category,
                "memo": entry.memo,
                "received": line.debit,
                "paid": line.credit,
                # With a search the balance would skip rows, so leave it out.
                "balance": None if search else running[key],
                "source_type": entry.source_type,
                "source_id": str(entry.source_id) if entry.source_id else None,
                "matched_on": line.matched_on,
            }
        )
    return {
        "from": date_from,
        "to": date_to,
        "accounts": summary,
        "opening": sum((row["opening"] for row in summary), ZERO),
        "received": sum((row["received"] for row in summary), ZERO),
        "paid": sum((row["paid"] for row in summary), ZERO),
        "closing": sum((row["closing"] for row in summary), ZERO),
        "by_category": sorted(by_category.values(), key=lambda row: -(row["received"] + row["paid"])),
        "rows": out[-limit:],
        "row_count": len(out),
        "closed_through": closed_through(restaurant),
    }


def _check_day(restaurant, day):
    if started_at(restaurant) is None:
        raise BooksError("Start the books first")
    if day > timezone.localdate():
        raise BooksError("The date cannot be in the future")
    closed = closed_through(restaurant)
    if closed and day <= closed:
        raise BooksError(f"{closed:%d %b %Y} is already closed. Use a later date, or reopen it")


def add_entry(restaurant, *, kind, amount, day, account, to_account=None, note="", request_id=None, user=None):
    """A transfer between accounts, other income, or the owner's own money."""
    if kind not in ENTRY_KINDS:
        raise BooksError("Choose what this entry is for")
    amount = money(amount)
    if amount <= 0:
        raise BooksError("Enter an amount more than zero")
    _check_day(restaurant, day)
    entry_id = request_id or uuid.uuid4()
    earlier = JournalEntry.objects.filter(restaurant=restaurant, source_type="cash_entry", source_id=entry_id).first()
    if earlier:
        return earlier
    if kind == "transfer":
        if to_account is None or to_account == account:
            raise BooksError("Choose two different accounts")
        wanted = {account.pk: -amount, to_account.pk: amount}
        detail = f"{account.name} to {to_account.name}"
    else:
        sign = -1 if kind == "owner_out" else 1
        wanted = {account.pk: sign * amount, _OTHER_SIDE[kind]: -sign * amount}
        detail = account.name
    memo = " · ".join(filter(None, [ENTRY_KINDS[kind], detail, note]))
    entry = settle(restaurant, "cash_entry", entry_id, day=day, wanted=wanted, memo=memo, user=user)
    # None means the same form was sent twice at the same moment.
    return entry or JournalEntry.objects.filter(source_id=entry_id, source_type="cash_entry").earliest("created_at")


def undo_entry(entry, user=None):
    if entry.source_type != "cash_entry":
        raise BooksError("This came from another screen. Change it there")
    memo = entry.memo.split("Reversed · ")[-1]
    undone = settle(
        entry.restaurant, "cash_entry", entry.source_id, day=entry.date, wanted={}, memo=memo, user=user
    )
    if undone is None:
        raise BooksError("This entry is already reversed")
    return undone


# --- closing the day -----------------------------------------------------------------------------


def cash_position(restaurant, day) -> dict:
    """Cash that should be in the drawer at the end of `day`, counted from the last closing."""
    lines = JournalLine.objects.filter(
        account__restaurant=restaurant, account__code=CASH, entry__status=JournalEntry.Status.POSTED
    )
    last = closed_through(restaurant)
    start = last + timedelta(days=1) if last and last < day else day
    earlier = lines.filter(entry__date__lt=start).aggregate(d=Sum("debit"), c=Sum("credit"))
    now = lines.filter(entry__date__range=(start, day)).aggregate(d=Sum("debit"), c=Sum("credit"))
    opening = (earlier["d"] or ZERO) - (earlier["c"] or ZERO)
    received, paid = now["d"] or ZERO, now["c"] or ZERO
    return {"from": start, "opening": opening, "received": received, "paid": paid, "expected": opening + received - paid}


@transaction.atomic
def close_day(restaurant, *, day, counted, note="", user=None) -> DayClosing:
    from apps.restaurants.models import RestaurantSettings

    # One person closes at a time.
    RestaurantSettings.objects.select_for_update().filter(restaurant=restaurant).first()
    _check_day(restaurant, day)
    counted = money(counted)
    if counted < 0:
        raise BooksError("Counted cash cannot be negative")
    now = cash_position(restaurant, day)
    difference = counted - now["expected"]
    if difference and not note.strip():
        raise BooksError(
            f"The cash is ₹{abs(difference)} {'over' if difference > 0 else 'short'}. Add a note to say why"
        )
    closing = DayClosing.objects.create(
        restaurant=restaurant,
        created_by=user,
        date=day,
        opening=now["opening"],
        received=now["received"],
        paid=now["paid"],
        expected=now["expected"],
        counted=counted,
        difference=difference,
        note=note.strip(),
    )
    if difference:
        settle(
            restaurant,
            "day_closing",
            closing.pk,
            day=day,
            wanted={CASH: difference, CASH_DIFFERENCE: -difference},
            memo=f"Cash {'over' if difference > 0 else 'short'} · {note.strip()}",
            user=user,
            exact_day=True,
        )
    return closing


@transaction.atomic
def reopen_day(closing: DayClosing, *, user=None) -> DayClosing:
    DayClosing.objects.select_for_update().get(pk=closing.pk)
    closing.refresh_from_db()
    if closing.reopened_at:
        raise BooksError("This day is already open")
    if closed_through(closing.restaurant) != closing.date:
        raise BooksError("Reopen the latest closed day first")
    closing.reopened_at = timezone.now()
    closing.reopened_by = user
    closing.save(update_fields=["reopened_at", "reopened_by", "updated_at"])
    if closing.difference:
        settle(
            closing.restaurant,
            "day_closing",
            closing.pk,
            day=closing.date,
            wanted={},
            memo="Day reopened",
            user=user,
            exact_day=True,
        )
    return closing


def match_lines(restaurant, line_ids, matched: bool) -> int:
    """Tick off lines found on the bank, UPI or card statement."""
    return (
        JournalLine.objects.filter(pk__in=line_ids, entry__restaurant=restaurant)
        .exclude(account__payment_kind="")
        .update(matched_on=timezone.localdate() if matched else None)
    )


def as_decimal(value, label="amount") -> Decimal:
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        number = None
    if number is None or not number.is_finite():
        raise BooksError(f"Enter a valid {label}")
    return number
