from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.accounting.defaults import ensure_chart_of_accounts
from apps.accounting.models import Account, JournalEntry, JournalLine


def _d(v) -> Decimal:
    return Decimal(str(v or 0))


def _line_totals_by_account(
    restaurant,
    *,
    as_of: date | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    account_ids=None,
) -> dict:
    """One grouped query: account_id → {debit, credit} for posted lines."""
    qs = JournalLine.objects.filter(
        entry__restaurant=restaurant,
        entry__status=JournalEntry.Status.POSTED,
    )
    if account_ids is not None:
        qs = qs.filter(account_id__in=account_ids)
    if as_of is not None:
        qs = qs.filter(entry__date__lte=as_of)
    if date_from is not None:
        qs = qs.filter(entry__date__gte=date_from)
    if date_to is not None:
        qs = qs.filter(entry__date__lte=date_to)
    rows = qs.values("account_id").annotate(d=Sum("debit"), c=Sum("credit"))
    return {row["account_id"]: {"d": _d(row["d"]), "c": _d(row["c"])} for row in rows}


def next_journal_number(restaurant) -> str:
    today = timezone.localdate()
    prefix = f"JV-{today.strftime('%Y%m')}-"
    last = (
        JournalEntry.objects.filter(restaurant=restaurant, number__startswith=prefix)
        .order_by("-number")
        .values_list("number", flat=True)
        .first()
    )
    seq = 1
    if last:
        try:
            seq = int(last.split("-")[-1]) + 1
        except ValueError:
            seq = JournalEntry.objects.filter(restaurant=restaurant).count() + 1
    return f"{prefix}{seq:04d}"


@transaction.atomic
def create_journal(
    *,
    restaurant,
    entry_date: date,
    lines: list[dict],
    memo: str = "",
    reference: str = "",
    number: str | None = None,
    post: bool = True,
    user=None,
) -> JournalEntry:
    """
    lines: [{account_id|account_code, debit, credit, narration?}]
    """
    ensure_chart_of_accounts(restaurant)
    if reference:
        existing = JournalEntry.objects.filter(
            restaurant=restaurant, reference=reference, status=JournalEntry.Status.POSTED
        ).first()
        if existing:
            return existing

    prepared = []
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    for row in lines:
        debit = _d(row.get("debit"))
        credit = _d(row.get("credit"))
        # Skip blank amounts (e.g. CGST half rounded to 0.00) without failing the voucher
        if debit == 0 and credit == 0:
            continue
        account = None
        if row.get("account_id"):
            account = Account.objects.filter(restaurant=restaurant, pk=row["account_id"]).first()
        elif row.get("account_code"):
            account = Account.objects.filter(restaurant=restaurant, code=row["account_code"]).first()
        if not account:
            raise ValueError(f"Account not found for line {row}")
        if debit < 0 or credit < 0:
            raise ValueError("Amounts must be non-negative")
        if debit > 0 and credit > 0:
            raise ValueError("A line cannot have both debit and credit")
        total_debit += debit
        total_credit += credit
        prepared.append((account, debit, credit, row.get("narration") or ""))

    if total_debit != total_credit:
        raise ValueError(f"Journal not balanced: debit {total_debit} ≠ credit {total_credit}")
    if total_debit == 0:
        raise ValueError("Journal has no amounts")

    entry = JournalEntry.objects.create(
        restaurant=restaurant,
        number=number or next_journal_number(restaurant),
        date=entry_date,
        memo=memo or "",
        reference=reference or "",
        status=JournalEntry.Status.DRAFT,
    )
    for account, debit, credit, narration in prepared:
        JournalLine.objects.create(
            entry=entry, account=account, debit=debit, credit=credit, narration=narration
        )
    if post:
        post_journal(entry, user=user)
    return entry


@transaction.atomic
def post_journal(entry: JournalEntry, user=None) -> JournalEntry:
    if entry.status == JournalEntry.Status.POSTED:
        return entry
    if entry.status == JournalEntry.Status.VOID:
        raise ValueError("Cannot post a void journal")
    if entry.total_debit != entry.total_credit:
        raise ValueError("Cannot post unbalanced journal")
    entry.status = JournalEntry.Status.POSTED
    entry.posted_at = timezone.now()
    entry.posted_by = user
    entry.save(update_fields=["status", "posted_at", "posted_by", "updated_at"])
    return entry


@transaction.atomic
def reverse_journal(entry: JournalEntry, *, user=None, entry_date: date | None = None) -> JournalEntry:
    """Cancel a posted entry with an opposite one, so the history stays complete."""
    JournalEntry.objects.select_for_update(no_key=True).get(pk=entry.pk)
    entry.refresh_from_db(fields=["status"])
    if entry.status != JournalEntry.Status.POSTED:
        raise ValueError("Only a posted journal can be reversed")
    if entry.source_type:
        raise ValueError("This entry came from another screen. Change or cancel it there, and the books will follow")
    return create_journal(
        restaurant=entry.restaurant,
        entry_date=entry_date or timezone.localdate(),
        lines=[
            {"account_id": line.account_id, "debit": line.credit, "credit": line.debit, "narration": line.narration}
            for line in entry.lines.all()
        ],
        memo=f"Reversal of {entry.number}",
        reference=f"reversal:{entry.id}",
        user=user,
    )


def account_balance(account: Account, *, as_of: date | None = None, posted_only: bool = True) -> Decimal:
    qs = JournalLine.objects.filter(account=account)
    if posted_only:
        qs = qs.filter(entry__status=JournalEntry.Status.POSTED)
    if as_of:
        qs = qs.filter(entry__date__lte=as_of)
    agg = qs.aggregate(d=Sum("debit"), c=Sum("credit"))
    debit = _d(agg["d"])
    credit = _d(agg["c"])
    # Assets & expenses: debit-normal; liabilities, equity, income: credit-normal
    if account.account_type in (Account.Type.ASSET, Account.Type.EXPENSE):
        return debit - credit
    return credit - debit


def trial_balance(restaurant, *, as_of: date | None = None, _ensured: bool = False) -> dict:
    if not _ensured:
        ensure_chart_of_accounts(restaurant)
    as_of = as_of or timezone.localdate()
    # Inactive accounts stay in: hiding one that holds a balance would unbalance the books.
    accounts = list(Account.objects.filter(restaurant=restaurant).order_by("code"))
    totals_by = _line_totals_by_account(restaurant, as_of=as_of, account_ids=[a.id for a in accounts])
    rows = []
    total_debit = Decimal("0")
    total_credit = Decimal("0")
    for account in accounts:
        agg = totals_by.get(account.id, {"d": Decimal("0"), "c": Decimal("0")})
        debit, credit = agg["d"], agg["c"]
        if debit == 0 and credit == 0:
            continue
        # Present TB as debit/credit columns (net side)
        if account.account_type in (Account.Type.ASSET, Account.Type.EXPENSE):
            net = debit - credit
            d, c = (net, Decimal("0")) if net >= 0 else (Decimal("0"), abs(net))
        else:
            net = credit - debit
            d, c = (Decimal("0"), net) if net >= 0 else (abs(net), Decimal("0"))
        total_debit += d
        total_credit += c
        rows.append(
            {
                "account_id": str(account.id),
                "code": account.code,
                "name": account.name,
                "account_type": account.account_type,
                "debit": d,
                "credit": c,
            }
        )
    return {
        "as_of": str(as_of),
        "rows": rows,
        "total_debit": total_debit,
        "total_credit": total_credit,
        "balanced": total_debit == total_credit,
    }


def profit_and_loss(restaurant, *, date_from: date, date_to: date, _ensured: bool = False) -> dict:
    if not _ensured:
        ensure_chart_of_accounts(restaurant)
    accounts = list(
        Account.objects.filter(
            restaurant=restaurant, account_type__in=[Account.Type.INCOME, Account.Type.EXPENSE]
        ).order_by("code")
    )
    totals_by = _line_totals_by_account(
        restaurant, date_from=date_from, date_to=date_to, account_ids=[a.id for a in accounts]
    )
    income_rows = []
    expense_rows = []
    income_total = Decimal("0")
    expense_total = Decimal("0")
    for account in accounts:
        agg = totals_by.get(account.id, {"d": Decimal("0"), "c": Decimal("0")})
        debit, credit = agg["d"], agg["c"]
        if account.account_type == Account.Type.INCOME:
            amount = credit - debit
            if amount == 0:
                continue
            income_total += amount
            income_rows.append({"code": account.code, "name": account.name, "amount": amount})
        else:
            amount = debit - credit
            if amount == 0:
                continue
            expense_total += amount
            expense_rows.append({"code": account.code, "name": account.name, "amount": amount})
    return {
        "from": str(date_from),
        "to": str(date_to),
        "income": income_rows,
        "expenses": expense_rows,
        "total_income": income_total,
        "total_expenses": expense_total,
        "net_profit": income_total - expense_total,
        **_profit_steps(income_rows, expense_rows),
    }


def _profit_steps(income_rows, expense_rows) -> dict:
    """Gross profit, then operating profit. Cash differences and tax are still operating costs."""

    def total(rows, *prefixes):
        return sum((row["amount"] for row in rows if row["code"].startswith(prefixes)), Decimal("0"))

    other_income = total(income_rows, "44")
    sales = sum((row["amount"] for row in income_rows), Decimal("0")) - other_income
    cost_of_sales = total(expense_rows, "5")
    operating = sum((row["amount"] for row in expense_rows), Decimal("0")) - cost_of_sales
    return {
        "sales": sales,
        "cost_of_sales": cost_of_sales,
        "gross_profit": sales - cost_of_sales,
        "operating_expenses": operating,
        "operating_profit": sales - cost_of_sales - operating,
        "other_income": other_income,
    }


def balance_sheet(restaurant, *, as_of: date | None = None) -> dict:
    ensure_chart_of_accounts(restaurant)
    as_of = as_of or timezone.localdate()
    accounts = list(
        Account.objects.filter(
            restaurant=restaurant,
            account_type__in=[Account.Type.ASSET, Account.Type.LIABILITY, Account.Type.EQUITY],
        ).order_by("code")
    )
    totals_by = _line_totals_by_account(restaurant, as_of=as_of, account_ids=[a.id for a in accounts])
    sections = {"asset": [], "liability": [], "equity": []}
    totals = {"asset": Decimal("0"), "liability": Decimal("0"), "equity": Decimal("0")}
    for account in accounts:
        agg = totals_by.get(account.id, {"d": Decimal("0"), "c": Decimal("0")})
        debit, credit = agg["d"], agg["c"]
        if account.account_type in (Account.Type.ASSET, Account.Type.EXPENSE):
            bal = debit - credit
        else:
            bal = credit - debit
        if bal == 0:
            continue
        sections[account.account_type].append({"code": account.code, "name": account.name, "amount": bal})
        totals[account.account_type] += bal

    # Close P&L into equity for BS presentation (COA already ensured above)
    pnl = profit_and_loss(
        restaurant,
        date_from=date(as_of.year, 1, 1),
        date_to=as_of,
        _ensured=True,
    )
    net = _d(pnl["net_profit"])
    # Profit from earlier years belongs to the owners too. Without it the sheet stops
    # balancing on the first day of every new year.
    earlier = _line_totals_by_account(
        restaurant,
        date_to=date(as_of.year - 1, 12, 31),
        account_ids=Account.objects.filter(
            restaurant=restaurant, account_type__in=[Account.Type.INCOME, Account.Type.EXPENSE]
        ).values("id"),
    )
    retained = sum((row["c"] - row["d"] for row in earlier.values()), Decimal("0"))
    if retained != 0:
        sections["equity"].append({"code": "3200", "name": "Retained earnings (earlier years)", "amount": retained})
        totals["equity"] += retained
    if net != 0:
        sections["equity"].append({"code": "3200", "name": "Current Year P&L", "amount": net})
        totals["equity"] += net

    return {
        "as_of": str(as_of),
        "assets": sections["asset"],
        "liabilities": sections["liability"],
        "equity": sections["equity"],
        "total_assets": totals["asset"],
        "total_liabilities": totals["liability"],
        "total_equity": totals["equity"],
        "total_liabilities_equity": totals["liability"] + totals["equity"],
        "balanced": totals["asset"] == (totals["liability"] + totals["equity"]),
    }


def ledger_for_account(restaurant, account: Account, *, date_from: date | None = None, date_to: date | None = None) -> dict:
    qs = JournalLine.objects.filter(
        account=account, entry__restaurant=restaurant, entry__status=JournalEntry.Status.POSTED
    ).select_related("entry")
    if date_from:
        qs = qs.filter(entry__date__gte=date_from)
    if date_to:
        qs = qs.filter(entry__date__lte=date_to)
    qs = qs.order_by("entry__date", "entry__created_at", "created_at")
    opening = account_balance(account, as_of=date_from - timedelta(days=1)) if date_from else Decimal("0")
    running = opening
    rows = []
    for line in qs:
        if account.account_type in (Account.Type.ASSET, Account.Type.EXPENSE):
            running += line.debit - line.credit
        else:
            running += line.credit - line.debit
        rows.append(
            {
                "id": str(line.id),
                "date": str(line.entry.date),
                "entry_id": str(line.entry_id),
                "number": line.entry.number,
                "memo": line.entry.memo,
                "narration": line.narration,
                "debit": line.debit,
                "credit": line.credit,
                "balance": running,
            }
        )
    return {
        "account": {"id": str(account.id), "code": account.code, "name": account.name, "type": account.account_type},
        "from": str(date_from) if date_from else None,
        "to": str(date_to) if date_to else None,
        "opening_balance": opening,
        "total_debit": sum((row["debit"] for row in rows), Decimal("0")),
        "total_credit": sum((row["credit"] for row in rows), Decimal("0")),
        "rows": rows,
        "closing_balance": running,
    }


def _outward_supplies(restaurant, *, date_from: date, date_to: date) -> dict:
    """Sales by tax rate, as billed. Never recalculated from today's rate."""
    from apps.accounting.books import returned_tax
    from apps.orders.models import Order

    orders = (
        Order.objects.filter(restaurant=restaurant, placed_at__date__gte=date_from, placed_at__date__lte=date_to)
        .exclude(status=Order.Status.CANCELLED)
        .only("tax", "total", "tax_lines", "delivery_fee", "packaging_fee", "returned_amount")
    )
    rates: dict[Decimal | None, dict] = {}
    returned = {"taxable": Decimal("0"), "tax": Decimal("0")}
    fees, count = Decimal("0"), 0
    for order in orders.iterator():
        count += 1
        charges = order.delivery_fee + order.packaging_fee
        fees += charges
        # Bills from before tax was kept by rate have one line, at an unknown rate.
        lines = order.tax_lines or [{"rate": None, "taxable": order.total - order.tax - charges, "tax": order.tax}]
        for line in lines:
            rate = None if line["rate"] is None else _d(line["rate"])
            row = rates.setdefault(rate, {"rate": rate, "taxable": Decimal("0"), "tax": Decimal("0")})
            row["taxable"] += _d(line["taxable"])
            row["tax"] += _d(line["tax"])
        if order.returned_amount:
            tax = returned_tax(order, order.returned_amount)
            returned["tax"] += tax
            returned["taxable"] += order.returned_amount - tax
    rows = sorted(rates.values(), key=lambda row: (row["rate"] is None, row["rate"] or 0))
    return {
        "rows": rows,
        "returned": returned,
        "fees": fees,
        "count": count,
        "net": sum((row["taxable"] for row in rows), Decimal("0")) - returned["taxable"],
        "tax": sum((row["tax"] for row in rows), Decimal("0")) - returned["tax"],
    }


def gst_summary(restaurant, *, date_from: date, date_to: date) -> dict:
    """
    Output tax from the bills, input tax from the Input GST Credit account.
    Splits CGST/SGST equally for intra-state (Kerala default).
    """
    settings_obj = getattr(restaurant, "settings", None)
    enabled = bool(getattr(settings_obj, "tax_enabled", False))
    rate = _d(settings_obj.tax_rate) if enabled else Decimal("0")
    inclusive = bool(getattr(settings_obj, "tax_inclusive", False))

    sales = _outward_supplies(restaurant, date_from=date_from, date_to=date_to)
    taxable_value = sales["net"]
    output_tax = sales["tax"]
    invoice_count = sales["count"]

    half = (output_tax / 2).quantize(Decimal("0.01"))
    # Input GST from Input GST Credit account movements in period
    input_acc = Account.objects.filter(restaurant=restaurant, code="1300").first()
    input_tax = Decimal("0")
    if input_acc:
        qs = JournalLine.objects.filter(
            account=input_acc,
            entry__status=JournalEntry.Status.POSTED,
            entry__date__gte=date_from,
            entry__date__lte=date_to,
        )
        agg = qs.aggregate(d=Sum("debit"), c=Sum("credit"))
        input_tax = _d(agg["d"]) - _d(agg["c"])
        if input_tax < 0:
            input_tax = Decimal("0")

    net_payable = output_tax - input_tax
    return {
        "from": str(date_from),
        "to": str(date_to),
        "enabled": enabled,
        "gstin": getattr(settings_obj, "gstin", ""),
        "gst_rate": rate,
        "tax_inclusive": inclusive,
        "outward": {
            "taxable_value": taxable_value,
            "cgst": half,
            "sgst": output_tax - half,
            "igst": Decimal("0"),
            "total_tax": output_tax,
            "invoice_count": invoice_count,
            "by_rate": sales["rows"],
            "returned": sales["returned"],
            "untaxed_charges": sales["fees"],
        },
        "inward": {
            "input_tax_credit": input_tax,
            "cgst": (input_tax / 2).quantize(Decimal("0.01")),
            "sgst": input_tax - (input_tax / 2).quantize(Decimal("0.01")),
        },
        "net_payable": net_payable,
        "gstr_notes": [
            "GSTR-1: report outward taxable supplies (Food/Beverage/Delivery sales).",
            "GSTR-3B: pay net GST (output − input credit) for the period.",
            "Food is supplied at the restaurant, so tax is split equally as CGST + SGST.",
        ],
    }


def sync_operational_books(restaurant, *, day: date | None = None, date_from=None, date_to=None, user=None) -> dict:
    """Post anything the books are missing. Safe to repeat."""
    from apps.accounting.books import check_books

    end = date_to or day or timezone.localdate()
    return {"date": str(end), **check_books(restaurant, date_from=date_from or day or end, date_to=end, user=user)}


def parse_day(value: str | None) -> date:
    if value:
        return datetime.strptime(value, "%Y-%m-%d").date()
    return timezone.localdate()
