"""Posts the books from the shop's records.

Every record that moves money or value (an order, a payment, a purchase, a wage...) has a
function below that says what the books should show for it, as {account: amount}, where a
debit is positive. `post` compares that with what is already posted for the record and
posts only the difference. So a record can be posted any number of times and counts once,
an edit becomes a correction, and a cancellation becomes a reversal.

Only what happened after the books were started is posted. Earlier records are covered by
the opening balances (see `start_books`).
"""

import logging
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import connection, transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from apps.accounting.defaults import PAYMENT_ACCOUNTS, ensure_chart_of_accounts
from apps.accounting.models import Account, DayClosing, JournalEntry, JournalLine

logger = logging.getLogger(__name__)

ZERO = Decimal("0")
PAISA = Decimal("0.01")

CASH = "1010"
RECEIVABLE = "1100"
RETURNS_DUE = "1150"
SUPPLIER_ADVANCE = "1160"
STAFF_ADVANCE = "1170"
STOCK = "1200"
INPUT_TAX = "1300"
PAYABLE = "2100"
CGST = "2210"
SGST = "2220"
STAFF_DUE = "2300"
BILLS_DUE = "2400"
SUBSCRIPTIONS = "2500"
OPENING = "3300"
SALES = "4100"
FEES = "4300"
OTHER_INCOME = "4400"
SALES_RETURNS = "4900"
FOOD_COST = "5100"
TAX_NOT_CLAIMED = "5150"
WASTAGE = "5300"
STOCK_DIFFERENCE = "5400"
PRICE_CHANGE = "5500"
WAGES = "6300"


class BooksError(ValueError):
    """Something the user can put right."""


def money(value) -> Decimal:
    return Decimal(value or 0).quantize(PAISA, ROUND_HALF_UP)


def combine(*parts) -> dict:
    total = {}
    for part in parts:
        for account, amount in part.items():
            total[account] = total.get(account, ZERO) + amount
    return total


def minus(part) -> dict:
    return {account: -amount for account, amount in part.items()}


def balance_into(account, part) -> dict:
    """Book whatever is left over to `account`, so debits equal credits."""
    return combine(part, {account: -sum(part.values(), ZERO)})


# --- payment accounts ----------------------------------------------------------------------------

_METHOD_WORDS = (
    ("bank", ("bank", "neft", "imps", "rtgs", "cheque", "transfer")),
    ("upi", ("upi", "gpay", "google pay", "phonepe", "paytm", "bhim")),
    ("card", ("card", "swipe", "visa", "rupay", "mastercard")),
    ("cash", ("cash",)),
)


def payment_kind(method: str) -> str:
    text = (method or "cash").strip().lower()
    for kind, words in _METHOD_WORDS:
        if any(word in text for word in words):
            return kind
    return "other"


def payment_account(restaurant, method="", account=None) -> Account:
    """The cash, bank, UPI or card account that a payment goes through."""
    if account is not None:
        if account.restaurant_id != restaurant.id or not account.payment_kind:
            raise BooksError("Choose a cash, bank, UPI or card account")
        return account
    ensure_chart_of_accounts(restaurant)
    accounts = Account.objects.filter(restaurant=restaurant)
    named = accounts.filter(name__iexact=(method or "").strip(), is_active=True).exclude(payment_kind="").first()
    return named or accounts.get(code=PAYMENT_ACCOUNTS[payment_kind(method)])


def subscription_account(restaurant) -> Account:
    """Food paid for ahead. A bill paid from it lowers what the shop owes, and moves no money."""
    ensure_chart_of_accounts(restaurant)
    return Account.objects.get(restaurant=restaurant, code=SUBSCRIPTIONS)


# --- posting -------------------------------------------------------------------------------------


def started_at(restaurant):
    settings = getattr(restaurant, "settings", None)
    return settings.books_started_at if settings else None


def closed_through(restaurant):
    return (
        DayClosing.objects.filter(restaurant=restaurant, reopened_at__isnull=True)
        .order_by("-date")
        .values_list("date", flat=True)
        .first()
    )


def open_day(restaurant, day):
    """The same day, or the first day that is still open."""
    start = started_at(restaurant)
    if start:
        day = max(day, timezone.localdate(start))
    closed = closed_through(restaurant)
    return closed + timedelta(days=1) if closed and day <= closed else day


def next_auto_number() -> str:
    # A sequence never makes one sale wait for another, unlike counting rows.
    with connection.cursor() as cursor:
        cursor.execute("SELECT nextval('accounting_auto_journal')")
        return f"AJ-{cursor.fetchone()[0]:06d}"


def _hold(restaurant, source_type, source_id):
    """Post one record at a time, and not while a day is being closed."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT 1 FROM restaurants_restaurantsettings WHERE restaurant_id = %s FOR SHARE", [restaurant.pk]
        )
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"{source_type}:{source_id}"])


def _account_ids(restaurant, keys) -> dict:
    codes = {key for key in keys if isinstance(key, str)}
    found = dict(Account.objects.filter(restaurant=restaurant, code__in=codes).values_list("code", "id"))
    if codes - found.keys():
        ensure_chart_of_accounts(restaurant)
        found = dict(Account.objects.filter(restaurant=restaurant, code__in=codes).values_list("code", "id"))
    return {key: found[key] if isinstance(key, str) else key for key in keys}


def booked(source_type, source_id) -> dict:
    rows = (
        JournalLine.objects.filter(
            entry__source_id=source_id,
            entry__source_type=source_type,
            entry__status=JournalEntry.Status.POSTED,
        )
        .values("account_id")
        .annotate(net=Sum("debit") - Sum("credit"))
    )
    return {row["account_id"]: row["net"] for row in rows}


@transaction.atomic
def settle(restaurant, source_type, source_id, *, day, wanted, memo="", user=None, exact_day=False):
    """Make the books show `wanted` for one record. Returns the new entry, or None if nothing changed."""
    _hold(restaurant, source_type, source_id)
    ids = _account_ids(restaurant, wanted)
    target = combine(*({ids[key]: money(amount)} for key, amount in wanted.items()))
    if sum(target.values(), ZERO):
        raise ValueError(f"{source_type} {source_id} does not balance: {wanted}")
    current = booked(source_type, source_id)
    change = {key: amount for key, amount in combine(target, minus(current)).items() if amount}
    if not change:
        return None
    if current:
        memo = f"{'Correction' if any(target.values()) else 'Reversed'} · {memo}"
    entry = JournalEntry.objects.create(
        restaurant=restaurant,
        number=next_auto_number(),
        date=day if exact_day else open_day(restaurant, day),
        memo=memo[:255],
        reference=f"{source_type}:{source_id}"[:64],
        source_type=source_type,
        source_id=source_id,
        status=JournalEntry.Status.POSTED,
        posted_at=timezone.now(),
        posted_by=user,
    )
    JournalLine.objects.bulk_create(
        JournalLine(entry=entry, account_id=key, debit=max(amount, ZERO), credit=max(-amount, ZERO))
        for key, amount in sorted(change.items(), key=lambda row: -row[1])
    )
    return entry


def post(kind, record, user=None, *, strict=False):
    """Bring the books up to date with one record.

    A fault here must not stop a sale. It is reported, and "Check the books" posts it later.
    """
    restaurant = record.restaurant
    start = started_at(restaurant)
    if start is None:
        return None
    try:
        with transaction.atomic():
            result = RULES[kind](record, start)
            if result is None:
                return None
            day, wanted, memo = result
            return settle(restaurant, kind, record.pk, day=day, wanted=wanted, memo=memo, user=user)
    except Exception as exc:
        if strict:
            raise
        logger.exception("Could not post %s %s to the books", kind, record.pk)
        _report_fault(restaurant, exc)
        return None


def unpost(kind, record, user=None):
    """The record is being deleted, so take it out of the books. Call before deleting it."""
    entry = JournalEntry.objects.filter(source_id=record.pk, source_type=kind).order_by("created_at").first()
    if entry is None:
        return None
    return settle(
        record.restaurant, kind, record.pk, day=entry.date, wanted={}, memo=entry.memo, user=user
    )


def _report_fault(restaurant, exc):
    from apps.notifications.models import Notification
    from apps.notifications.services import notify

    unread = Notification.objects.filter(restaurant=restaurant, kind="books_problem", is_read=False, read_by=None)
    if not unread.exists():
        notify(
            restaurant,
            "books_problem",
            "Accounts need a check",
            "A transaction was saved but not added to the accounts. Open Accounting and press Check the books.",
        )


# --- what each record should show ----------------------------------------------------------------


def _tax_parts(tax) -> dict:
    half = money(tax / 2)
    return {CGST: half, SGST: tax - half}


def sale_lines(order) -> dict:
    """The bill as issued, less anything given back for it."""
    fees = order.delivery_fee + order.packaging_fee
    sale = combine(
        {RECEIVABLE: order.total, SALES: -(order.total - order.tax - fees), FEES: -fees},
        minus(_tax_parts(order.tax)),
    )
    return combine(sale, _returned_lines(order, order.returned_amount))


def returned_tax(order, amount) -> Decimal:
    return money(order.tax * amount / order.total) if order.total else ZERO


def _returned_lines(order, amount) -> dict:
    if not amount:
        return {}
    tax = returned_tax(order, amount)
    return combine({RECEIVABLE: -amount, SALES_RETURNS: amount - tax}, _tax_parts(tax))


def _order(order, start):
    cancelled = order.status == order.Status.CANCELLED
    wanted = {} if cancelled else sale_lines(order)
    if order.created_at < start:
        # The opening balances hold this order as it stood. Book only what changed since.
        if cancelled and (order.cancelled_at is None or order.cancelled_at < start):
            return None
        later = order.payments.filter(lowers_sale=True, created_at__gte=start).aggregate(s=Sum("amount"))["s"] or ZERO
        order_then = combine(sale_lines(order), minus(_returned_lines(order, later)))
        wanted = combine(wanted, minus(order_then))
    return timezone.localdate(order.placed_at), wanted, f"Sale {order.number}"


def _through(record):
    """Records made outside the app's forms may not have an account yet."""
    return record.account_id or payment_account(record.restaurant, record.method).pk


def _orderpayment(payment, start):
    if payment.created_at < start or payment.receipt_id:
        # A receipt covers several bills and is booked once, as the amount received.
        return None
    refund = payment.kind == payment.Kind.REFUND
    amount = -payment.amount if refund else payment.amount
    memo = f"{'Refund' if refund else 'Payment'} · {payment.order.number} · {payment.method}"
    return payment.paid_on, {_through(payment): amount, RECEIVABLE: -amount}, memo


def _stock_value(row) -> Decimal:
    amount = row.amount or ZERO
    return -amount if row.quantity < 0 else amount


def _stock_lines(rows, *, made_into=FOOD_COST) -> dict:
    """Stock going in and out. `made_into` takes the ingredients, including peel and trim."""
    from apps.inventory.models import InventoryLedger

    kinds = InventoryLedger.Type
    contra = {
        kinds.OPENING: OPENING,
        kinds.SALES_CONSUMPTION: FOOD_COST,
        kinds.SALE_CANCELLED: FOOD_COST,
        kinds.COST_CHANGE: PRICE_CHANGE,
        kinds.PRODUCTION_CONSUMPTION: made_into,
        kinds.STOCK_IN: made_into,
    }
    parts = []
    for row in rows:
        account = contra.get(row.entry_type, STOCK_DIFFERENCE)
        if row.entry_type == kinds.WASTE:
            in_a_dish = row.source_type and row.waste_kind == InventoryLedger.WasteKind.PROCESS
            account = made_into if in_a_dish else WASTAGE
        value = _stock_value(row)
        parts.append({STOCK: value, account: -value})
    return combine(*parts)


def _rows(source_type, source_ids, start):
    from apps.inventory.models import InventoryLedger

    return list(
        InventoryLedger.objects.filter(source_type=source_type, source_id__in=source_ids, created_at__gte=start)
    )


def _line_ids(order) -> list:
    """Also the lines taken off the bill, whose stock went back."""
    from apps.orders.models import OrderItem

    return list(OrderItem.every.filter(order=order).values_list("pk", flat=True))


def _order_stock(order, start):
    rows = _rows("orderitem", _line_ids(order), start)
    return timezone.localdate(order.placed_at), _stock_lines(rows), f"Food cost {order.number}"


def _stock(row, start):
    if row.created_at < start:
        return None
    memo = f"{row.get_entry_type_display()} · {row.item.name}"
    return row.occurred_on, _stock_lines([row]), f"{memo} · {row.note}" if row.note else memo


def _batch(batch, start):
    rows = _rows("productionbatch", [batch.pk], start)
    day = min((row.occurred_on for row in rows), default=timezone.localdate())
    return day, _stock_lines(rows, made_into=STOCK_DIFFERENCE), f"Production · {batch.product_name}"


def _purchase(po, start):
    from apps.inventory.models import InventoryLedger

    rows = _rows("purchaseitem", list(po.lines.values_list("pk", flat=True)), start)
    if not rows:
        return None
    bought = [row for row in rows if row.entry_type == InventoryLedger.Type.PURCHASE]
    other = [row for row in rows if row.entry_type != InventoryLedger.Type.PURCHASE]
    tax = po.total - sum((line.quantity * line.unit_cost for line in po.lines.all()), ZERO).quantize(PAISA)
    bill = {
        STOCK: sum((_stock_value(row) for row in bought), ZERO),
        INPUT_TAX if po.tax_claimed else TAX_NOT_CLAIMED: tax,
        PAYABLE: -po.total,
    }
    wanted = combine(balance_into(STOCK_DIFFERENCE, bill), _stock_lines(other))
    return rows[0].occurred_on, wanted, f"Purchase {po.number} · {po.supplier.name}"


def _purchasepayment(payment, start):
    if payment.created_at < start:
        return None
    po = payment.purchase
    if payment.supplier_payment_id or payment.source == payment.Source.CREDIT:
        # Booked with the whole supplier payment, or when the supplier gave the credit.
        return None
    from_advance = payment.source == payment.Source.ADVANCE
    wanted = {PAYABLE: payment.amount, SUPPLIER_ADVANCE if from_advance else _through(payment): -payment.amount}
    return payment.paid_at, wanted, f"Paid {po.supplier.name} · {po.number} · {payment.method}"


def _supplierpayment(payment, start):
    if payment.created_at < start:
        return None
    back = payment.kind == payment.Kind.REFUND
    paid = {
        SUPPLIER_ADVANCE: payment.advance_amount,
        PAYABLE: payment.amount - payment.advance_amount,
        _through(payment): -payment.amount,
    }
    memo = f"{'Money back from' if back else 'Paid'} {payment.supplier.name} · {payment.method}"
    return payment.paid_on, minus(paid) if back else paid, memo


def _customerreceipt(receipt, start):
    if receipt.created_at < start:
        return None
    wanted = {_through(receipt): receipt.amount, RECEIVABLE: -receipt.amount}
    return receipt.paid_on, wanted, f"Received from {receipt.customer.name} · {receipt.method}"


def _mealpayment(payment, start):
    """Money for food not served yet. It becomes a sale meal by meal."""
    if payment.created_at < start:
        return None
    back = payment.kind == payment.Kind.REFUND
    received = {_through(payment): payment.amount, SUBSCRIPTIONS: -payment.amount}
    name = payment.subscription.customer.name
    memo = f"{'Subscription refund' if back else 'Subscription paid'} · {name} · {payment.method}"
    return payment.paid_on, minus(received) if back else received, memo


def _mealsubscription(subscription, start):
    """Unused money the shop kept when the subscription was closed."""
    closed = subscription.closed_at
    if closed and closed < start:
        return None
    kept = subscription.amount_kept
    day = timezone.localdate(closed)
    return day, {SUBSCRIPTIONS: kept, OTHER_INCOME: -kept}, f"Unused subscription · {subscription.customer.name}"


def _bill(bill, start):
    owed = bill.confirmed_at and not bill.cancelled_at
    if bill.confirmed_at and bill.confirmed_at < start:
        return None
    wanted = {expense_account(bill.category): bill.amount, BILLS_DUE: -bill.amount} if owed else {}
    return bill.bill_date, wanted, " · ".join(filter(None, [bill.category.name, bill.payee, bill.reference]))


def _billpayment(payment, start):
    if payment.created_at < start:
        return None
    wanted = {BILLS_DUE: payment.amount, _through(payment): -payment.amount}
    return payment.paid_on, wanted, f"Paid {payment.bill.payee} · {payment.method}"


def _staffadvance(advance, start):
    if advance.created_at < start:
        return None
    back = advance.kind == advance.Kind.RETURNED
    given = {STAFF_ADVANCE: advance.amount, _through(advance): -advance.amount}
    memo = f"{'Advance returned by' if back else 'Advance to'} {advance.staff.name} · {advance.method}"
    return advance.paid_on, minus(given) if back else given, memo


def _return(ret, start):
    """Goods sent back wait in "returns receivable" until the supplier gives credit."""
    from apps.inventory.models import InventoryLedger

    rows = _rows("stockreturn", [ret.pk], start)
    wanted = {}
    if rows:
        sent = [row for row in rows if row.entry_type == InventoryLedger.Type.RETURN]
        other = [row for row in rows if row.entry_type != InventoryLedger.Type.RETURN]
        po = ret.purchase
        tax = money(ret.value * po.tax_rate / (100 + po.tax_rate)) if po else ZERO
        wanted = combine(
            balance_into(
                STOCK_DIFFERENCE,
                {
                    STOCK: sum((_stock_value(row) for row in sent), ZERO),
                    INPUT_TAX if po and po.tax_claimed else TAX_NOT_CLAIMED: -tax,
                    RETURNS_DUE: ret.value,
                },
            ),
            _stock_lines(other),
        )
    if ret.status == ret.Status.CREDITED and ret.updated_at >= start:
        credit = {RETURNS_DUE: -ret.value, PAYABLE: ret.credited_amount}
        wanted = combine(wanted, balance_into(STOCK_DIFFERENCE, credit))
    if not wanted:
        return None
    supplier = ret.supplier.name if ret.supplier else "supplier"
    return timezone.localdate(ret.updated_at), wanted, f"Return to {supplier} · {ret.item.name}"


_EXPENSE_WORDS = (
    ("6100", ("rent",)),
    ("6200", ("electric", "water", "gas", "internet", "utilit")),
    ("6300", ("salary", "wage", "payroll", "people")),
    ("6400", ("market", "ads")),
    ("6500", ("maint", "repair", "clean")),
    ("6600", ("tax", "gst")),
    ("6700", ("event", "cater")),
)


def expense_account(category):
    if category.account_id:
        return category.account_id
    text = f"{category.full_path} {category.name}".lower()
    return next((code for code, words in _EXPENSE_WORDS if any(word in text for word in words)), "6900")


def _expense(expense, start):
    if expense.created_at < start:
        return None
    wanted = {expense_account(expense.category): expense.amount, _through(expense): -expense.amount}
    return expense.date, wanted, " · ".join(filter(None, [expense.category.name, expense.payee, expense.note]))


def _owed_to_staff(record, amount, approved, start, memo, advance=ZERO):
    """`advance` is the part of the pay this person already received."""
    if approved and (record.approved_at is None or record.approved_at < start):
        return None
    wanted = {WAGES: amount + advance, STAFF_DUE: -amount, STAFF_ADVANCE: -advance} if approved else {}
    return timezone.localdate(record.approved_at), wanted, memo


def _payrollrun(run, start):
    approved = run.status != run.Status.DRAFT
    advance = run.slips.filter(advance_tracked=True).aggregate(s=Sum("advance"))["s"] or ZERO
    return _owed_to_staff(run, run.total, approved, start, f"Payroll {run.period}", advance)


def _dailywage(wage, start):
    return _owed_to_staff(wage, wage.amount, wage.approved, start, f"Wage · {wage.staff.name} · {wage.date}")


def _payrollpayment(payment, start):
    if payment.created_at < start:
        return None
    staff = (payment.payslip or payment.daily_wage).staff
    wanted = {STAFF_DUE: payment.amount, STAFF_ADVANCE if payment.from_advance else _through(payment): -payment.amount}
    return timezone.localdate(payment.paid_at), wanted, f"Paid {staff.name} · {payment.method}"


RULES = {
    "order": _order,
    "order_stock": _order_stock,
    "orderpayment": _orderpayment,
    "stock": _stock,
    "batch": _batch,
    "purchase": _purchase,
    "purchasepayment": _purchasepayment,
    "supplierpayment": _supplierpayment,
    "customerreceipt": _customerreceipt,
    "return": _return,
    "expense": _expense,
    "mealpayment": _mealpayment,
    "mealsubscription": _mealsubscription,
    "bill": _bill,
    "billpayment": _billpayment,
    "staffadvance": _staffadvance,
    "payrollrun": _payrollrun,
    "dailywage": _dailywage,
    "payrollpayment": _payrollpayment,
}


# --- checking ------------------------------------------------------------------------------------


def _records(restaurant, date_from, date_to):
    """Every record that may have changed the books in this period."""
    from apps.customers.models import CustomerReceipt
    from apps.expenses.models import Bill, BillPayment, Expense
    from apps.inventory.models import InventoryLedger, PurchaseOrder, PurchasePayment, StockReturn, SupplierPayment
    from apps.meal_plans.models import MealPayment, MealSubscription
    from apps.orders.models import Order, OrderPayment
    from apps.production.models import ProductionBatch
    from apps.staff.models import DailyWageSettlement, PayrollPayment, PayrollRun, StaffAdvance

    def touched(field):
        """Dated in the period, or changed during it."""
        return Q(**{f"{field}__range": (date_from, date_to)}) | Q(updated_at__date__range=(date_from, date_to))

    for order in Order.objects.filter(touched("placed_at__date"), restaurant=restaurant).iterator():
        yield "order", order
        yield "order_stock", order
    sources = (
        ("orderpayment", OrderPayment.objects.select_related("order"), "paid_on"),
        ("expense", Expense.objects.select_related("category__parent"), "date"),
        ("stock", InventoryLedger.objects.filter(source_type="").select_related("item"), "occurred_on"),
        ("purchase", PurchaseOrder.objects.select_related("supplier"), "created_at__date"),
        ("purchasepayment", PurchasePayment.objects.select_related("purchase__supplier"), "paid_at"),
        ("supplierpayment", SupplierPayment.objects.select_related("supplier"), "paid_on"),
        ("customerreceipt", CustomerReceipt.objects.select_related("customer"), "paid_on"),
        ("mealpayment", MealPayment.objects.select_related("subscription__customer"), "paid_on"),
        ("mealsubscription", MealSubscription.objects.select_related("customer"), "closed_at__date"),
        ("bill", Bill.objects.select_related("category__parent"), "bill_date"),
        ("billpayment", BillPayment.objects.select_related("bill"), "paid_on"),
        ("staffadvance", StaffAdvance.objects.select_related("staff"), "paid_on"),
        ("return", StockReturn.objects.select_related("purchase", "supplier", "item"), "created_at__date"),
        ("batch", ProductionBatch.objects.filter(posted=True), "created_at__date"),
        ("payrollrun", PayrollRun.objects.all(), "created_at__date"),
        ("dailywage", DailyWageSettlement.objects.select_related("staff"), "date"),
        ("payrollpayment", PayrollPayment.objects.all(), "paid_at__date"),
    )
    for kind, queryset, field in sources:
        for record in queryset.filter(touched(field), restaurant=restaurant).iterator():
            yield kind, record


def check_books(restaurant, *, date_from, date_to, user=None) -> dict:
    """Go through the records again and post anything the books are missing."""
    if started_at(restaurant) is None:
        raise BooksError("Start the books first")
    checked, posted, faults = 0, [], []
    for kind, record in _records(restaurant, date_from, date_to):
        record.restaurant = restaurant
        checked += 1
        try:
            entry = post(kind, record, user, strict=True)
        except Exception as exc:
            logger.exception("Books check: %s %s", kind, record.pk)
            faults.append(f"{kind} {record.pk}: {exc}")
            continue
        if entry:
            posted.append(entry.number)
    return {"checked": checked, "journals": posted, "count": len(posted), "problems": faults}


def balances(restaurant, codes) -> dict:
    """Debit balance of each account."""
    rows = (
        JournalLine.objects.filter(
            account__restaurant=restaurant, account__code__in=codes, entry__status=JournalEntry.Status.POSTED
        )
        .values("account__code")
        .annotate(net=Sum("debit") - Sum("credit"))
    )
    return {**dict.fromkeys(codes, ZERO), **{row["account__code"]: row["net"] for row in rows}}


def record_totals(restaurant) -> dict:
    """The same figures worked out from the shop's records, without using the books."""
    from apps.expenses.models import Bill
    from apps.inventory.models import InventoryItem, PurchaseOrder, StockReturn
    from apps.inventory.suppliers import advances_held
    from apps.meal_plans.services import unused_money
    from apps.orders.models import Order
    from apps.staff.advances import advances_owed
    from apps.staff.models import DailyWageSettlement, PayrollRun

    def total(queryset, expression):
        return money(queryset.aggregate(s=Sum(expression))["s"])

    orders = Order.objects.filter(restaurant=restaurant)
    cancelled = Q(status=Order.Status.CANCELLED)
    bills = PurchaseOrder.objects.filter(restaurant=restaurant).exclude(status=PurchaseOrder.Status.CANCELLED)
    arrived = bills.filter(lines__received_qty__gt=0).distinct().values("pk")
    returns = StockReturn.objects.filter(restaurant=restaurant)
    wages = DailyWageSettlement.objects.filter(restaurant=restaurant, approved=True)
    runs = PayrollRun.objects.filter(restaurant=restaurant).exclude(status=PayrollRun.Status.DRAFT)
    return {
        RECEIVABLE: total(orders.exclude(cancelled), F("total") - F("returned_amount") - F("amount_paid"))
        - total(orders.filter(cancelled), F("amount_paid")),
        RETURNS_DUE: total(returns.filter(status=StockReturn.Status.APPROVED), F("value")),
        STOCK: total(
            InventoryItem.objects.filter(restaurant=restaurant, deleted_at__isnull=True), F("quantity") * F("cost")
        ),
        PAYABLE: -(
            total(PurchaseOrder.objects.filter(pk__in=arrived), F("total") - F("returned_amount") - F("amount_paid"))
            - total(bills.exclude(pk__in=arrived), F("amount_paid"))
            - total(returns, F("unused_credit"))
        ),
        SUPPLIER_ADVANCE: advances_held(restaurant=restaurant),
        STAFF_ADVANCE: sum(advances_owed(restaurant, drafts=False).values(), ZERO),
        SUBSCRIPTIONS: -unused_money(restaurant),
        BILLS_DUE: -total(
            Bill.objects.filter(restaurant=restaurant, confirmed_at__isnull=False, cancelled_at__isnull=True),
            F("amount") - F("amount_paid"),
        ),
        STAFF_DUE: -(total(wages, F("amount") - F("amount_paid")) + total(runs, F("total") - F("amount_paid"))),
    }


_CHECK_NAMES = {
    RECEIVABLE: "Customers owe you",
    RETURNS_DUE: "Supplier returns waiting for credit",
    STOCK: "Stock on hand",
    PAYABLE: "You owe suppliers",
    SUPPLIER_ADVANCE: "Advances paid to suppliers",
    STAFF_DUE: "You owe staff",
    STAFF_ADVANCE: "Advances paid to staff",
    BILLS_DUE: "Other bills to pay",
    SUBSCRIPTIONS: "Food subscriptions paid ahead",
}
_OWED = (PAYABLE, STAFF_DUE, BILLS_DUE, SUBSCRIPTIONS)


def books_status(restaurant) -> dict:
    """Compare the books with the shop's own records."""
    start = started_at(restaurant)
    records = record_totals(restaurant)
    inside = balances(restaurant, list(_CHECK_NAMES))
    checks = []
    for code, name in _CHECK_NAMES.items():
        sign = -1 if code in _OWED else 1
        difference = inside[code] - records[code]
        checks.append(
            {
                "code": code,
                "name": name,
                "books": inside[code] * sign,
                "records": records[code] * sign,
                "difference": difference * sign,
                # Stock value is rounded on each movement, so it may be a few paise out.
                "ok": abs(difference) < (5 if code == STOCK else PAISA),
            }
        )
    return {
        "started_at": start,
        "closed_through": closed_through(restaurant),
        "checks": checks,
        "ok": start is not None and all(check["ok"] for check in checks),
    }


@transaction.atomic
def start_books(restaurant, *, counted: dict, user=None):
    """Begin automatic posting, from the money the owner counted and the records as they stand.

    `counted` is {"cash": amount, "bank": ..., "upi": ..., "card": ...}. Journals made before
    today stay as they are. One opening entry brings each balance to its true figure.
    """
    from apps.restaurants.models import RestaurantSettings

    settings, _ = RestaurantSettings.objects.get_or_create(
        restaurant=restaurant, defaults={"books_started_at": None}
    )
    settings = RestaurantSettings.objects.select_for_update().get(pk=settings.pk)
    if settings.books_started_at:
        raise BooksError("The books are already running")
    ensure_chart_of_accounts(restaurant)
    for kind, code in PAYMENT_ACCOUNTS.items():
        Account.objects.filter(restaurant=restaurant, code=code, payment_kind="").update(payment_kind=kind)
    target = {PAYMENT_ACCOUNTS[kind]: money(amount) for kind, amount in counted.items()}
    target = {**dict.fromkeys(PAYMENT_ACCOUNTS.values(), ZERO), **target, **record_totals(restaurant)}
    now = balances(restaurant, list(target))
    opening = balance_into(OPENING, {code: target[code] - now[code] for code in target})
    entry = settle(
        restaurant,
        "opening",
        restaurant.pk,
        day=timezone.localdate(),
        wanted=opening,
        memo="Opening balances",
        user=user,
        exact_day=True,
    )
    settings.books_started_at = timezone.now()
    settings.save(update_fields=["books_started_at", "updated_at"])
    restaurant.settings = settings
    return entry
