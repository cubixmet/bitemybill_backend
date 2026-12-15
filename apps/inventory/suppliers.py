"""What passes between the shop and a supplier: bills, payments, advances and returns."""

import re
from decimal import Decimal
from difflib import SequenceMatcher

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.accounting import books
from apps.accounting.forms import already_saved, money_fields, row, statement
from apps.inventory.models import InventoryItem, PurchaseOrder, PurchasePayment, StockReturn, Supplier, SupplierPayment

ZERO = Decimal("0")

# Words that say nothing about who the supplier is.
_FILLER = {"the", "and", "co", "company", "pvt", "private", "ltd", "limited", "traders", "trading", "stores", "store", "ms"}


def _plain(name) -> str:
    words = re.findall(r"\w+", (name or "").lower())
    return " ".join([w for w in words if w not in _FILLER] or words)


def _phone(text) -> str:
    return re.sub(r"\D", "", text or "")[-10:]


def similar_suppliers(restaurant, *, name="", phone="", gstin="", skip=None) -> list[dict]:
    """Suppliers that may be the same one. `certain` means the phone, GSTIN or name matches."""
    name, phone, gstin = _plain(name), _phone(phone), (gstin or "").strip().upper()
    found = []
    for supplier in Supplier.objects.filter(restaurant=restaurant).exclude(pk=skip):
        other, reasons, certain = _plain(supplier.name), [], False
        if gstin and supplier.gstin == gstin:
            reasons.append("Same GSTIN")
            certain = True
        if len(phone) >= 7 and _phone(supplier.phone) == phone:
            reasons.append("Same phone number")
            certain = True
        if name and other == name:
            reasons.append("Same name")
            certain = True
        elif len(name) >= 3 and (
            other.startswith(name) or name.startswith(other) or SequenceMatcher(None, name, other).ratio() >= 0.82
        ):
            reasons.append("Similar name")
        if reasons:
            found.append(
                {
                    "id": str(supplier.id),
                    "name": supplier.name,
                    "phone": supplier.phone,
                    "gstin": supplier.gstin,
                    "reason": ", ".join(reasons),
                    "certain": certain,
                }
            )
    return sorted(found, key=lambda match: not match["certain"])[:5]


# --- balances ------------------------------------------------------------------------------------


def _sum(queryset, field="amount") -> Decimal:
    return queryset.aggregate(s=Sum(field))["s"] or ZERO


def advances_held(**of) -> Decimal:
    """Advances not yet used against a bill. Pass supplier=... or restaurant=..."""
    money = SupplierPayment.objects.filter(**of)
    owner = {("purchase__supplier" if key == "supplier" else key): value for key, value in of.items()}
    used = PurchasePayment.objects.filter(**owner, source=PurchasePayment.Source.ADVANCE)
    Kind = SupplierPayment.Kind
    return (
        _sum(money.filter(kind=Kind.PAYMENT), "advance_amount")
        - _sum(money.filter(kind=Kind.REFUND), "advance_amount")
        - _sum(used)
    )


def supplier_balances(supplier) -> dict:
    bills = PurchaseOrder.objects.filter(supplier=supplier).exclude(status=PurchaseOrder.Status.CANCELLED)
    received = sum((po.pending_amount for po in bills.filter(status__in=_ARRIVED)), ZERO)
    credit = _sum(StockReturn.objects.filter(supplier=supplier), "unused_credit")
    advance = advances_held(supplier=supplier)
    return {"owed": received, "advance": advance, "return_credit": credit, "net": received - advance - credit}


_ARRIVED = (PurchaseOrder.Status.RECEIVED, PurchaseOrder.Status.PAID)


# --- paying --------------------------------------------------------------------------------------


def _lock(supplier):
    Supplier.objects.select_for_update(no_key=True).get(pk=supplier.pk)


def _pay_bill(po, amount, *, payment=None, source=PurchasePayment.Source.MONEY, user=None, day=None):
    part = PurchasePayment.objects.create(
        restaurant=po.restaurant,
        purchase=po,
        amount=amount,
        method=payment.method if payment else dict(PurchasePayment.Source.choices)[source],
        account=payment.account if payment else None,
        paid_at=payment.paid_on if payment else day or timezone.localdate(),
        reference=payment.reference if payment else "",
        note=payment.note if payment else "",
        source=source,
        supplier_payment=payment,
        created_by=user,
    )
    po.amount_paid += amount
    po.refresh_payment_status()
    books.post("purchasepayment", part, user)
    return part


def _open_bills(supplier, only=None):
    bills = PurchaseOrder.objects.filter(supplier=supplier, status__in=_ARRIVED)
    if only:
        bills = PurchaseOrder.objects.filter(supplier=supplier, pk__in=only).exclude(
            status=PurchaseOrder.Status.CANCELLED
        )
    locked = bills.order_by("created_at", "id").select_for_update(no_key=True)
    return [po for po in locked if po.pending_amount > 0]


@transaction.atomic
def pay_supplier(supplier, data, *, user=None) -> SupplierPayment:
    """Pay any amount. The oldest bills are settled first and the rest is kept as an advance.

    `bills` picks the bills to settle. `as_advance` settles none.
    """
    _lock(supplier)
    earlier = already_saved(SupplierPayment, supplier.restaurant, data.get("request_id"), supplier_id=supplier.pk)
    if earlier:
        return earlier
    left = data["amount"]
    payment = SupplierPayment.objects.create(
        supplier=supplier, amount=left, **money_fields(supplier.restaurant, data, user)
    )
    for po in [] if data.get("as_advance") else _open_bills(supplier, data.get("bills")):
        part = min(left, po.pending_amount)
        if part <= 0:
            break
        _pay_bill(po, part, payment=payment, user=user)
        left -= part
    payment.advance_amount = left
    payment.save(update_fields=["advance_amount", "updated_at"])
    books.post("supplierpayment", payment, user)
    return payment


@transaction.atomic
def use_credit(po: PurchaseOrder, *, amount=None, user=None) -> Decimal:
    """Settle a bill with what the supplier already holds: return credit first, then advances."""
    supplier = po.supplier
    _lock(supplier)
    po = PurchaseOrder.objects.select_for_update(no_key=True).get(pk=po.pk)
    if po.status == PurchaseOrder.Status.CANCELLED:
        raise ValueError("This purchase is cancelled")
    wanted = po.pending_amount if amount is None else min(amount, po.pending_amount)
    if wanted <= 0:
        raise ValueError("Nothing is left to pay on this bill")
    left = wanted
    returns = StockReturn.objects.filter(supplier=supplier, unused_credit__gt=0).order_by("created_at")
    for ret in returns.select_for_update(of=("self",)):
        part = min(left, ret.unused_credit)
        if part <= 0:
            break
        ret.unused_credit -= part
        ret.save(update_fields=["unused_credit", "updated_at"])
        _pay_bill(po, part, source=PurchasePayment.Source.CREDIT, user=user)
        left -= part
    part = min(left, advances_held(supplier=supplier))
    if part > 0:
        _pay_bill(po, part, source=PurchasePayment.Source.ADVANCE, user=user)
        left -= part
    if left == wanted:
        raise ValueError(f"{supplier.name} holds no advance or credit")
    return wanted - left


@transaction.atomic
def supplier_refund(supplier, data, *, user=None) -> SupplierPayment:
    """The supplier gives money back, out of the advance first and then out of return credit."""
    _lock(supplier)
    earlier = already_saved(SupplierPayment, supplier.restaurant, data.get("request_id"), supplier_id=supplier.pk)
    if earlier:
        return earlier
    amount = data["amount"]
    held = supplier_balances(supplier)
    if amount > held["advance"] + held["return_credit"]:
        raise ValueError(f"{supplier.name} holds only ₹{held['advance'] + held['return_credit']} of yours")
    from_advance = min(amount, held["advance"])
    left = amount - from_advance
    for ret in StockReturn.objects.filter(supplier=supplier, unused_credit__gt=0).order_by("created_at"):
        part = min(left, ret.unused_credit)
        ret.unused_credit -= part
        ret.save(update_fields=["unused_credit", "updated_at"])
        left -= part
    payment = SupplierPayment.objects.create(
        supplier=supplier,
        kind=SupplierPayment.Kind.REFUND,
        amount=amount,
        advance_amount=from_advance,
        **money_fields(supplier.restaurant, data, user),
    )
    books.post("supplierpayment", payment, user)
    return payment


@transaction.atomic
def undo_payment(payment: SupplierPayment, *, user=None):
    """Take back a payment entered by mistake. The books keep both the entry and its reversal."""
    supplier = payment.supplier
    _lock(supplier)
    if payment.kind == SupplierPayment.Kind.REFUND:
        raise ValueError("Money received from a supplier cannot be undone here. Record a payment instead")
    if payment.advance_amount > advances_held(supplier=supplier):
        raise ValueError("Part of this advance was already used on a bill")
    parts = list(payment.allocations.select_related("purchase"))
    locked = PurchaseOrder.objects.select_for_update(no_key=True).in_bulk([part.purchase_id for part in parts])
    for part in parts:
        po = locked[part.purchase_id]
        po.amount_paid -= part.amount
        part.delete()
        po.refresh_payment_status()
    books.unpost("supplierpayment", payment, user)
    payment.delete()


@transaction.atomic
def merge_suppliers(keep: Supplier, extra: Supplier):
    """Move everything from a duplicate to the supplier that stays."""
    if keep.pk == extra.pk or keep.restaurant_id != extra.restaurant_id:
        raise ValueError("Choose two different suppliers")
    list(Supplier.objects.select_for_update().filter(pk__in=[keep.pk, extra.pk]).order_by("pk"))
    for model in (PurchaseOrder, StockReturn, SupplierPayment):
        model.objects.filter(supplier=extra).update(supplier=keep)
    InventoryItem.objects.filter(restaurant=keep.restaurant, supplier_name=extra.name).update(supplier_name=keep.name)
    for field in ("contact", "phone", "email", "address", "gstin"):
        if not getattr(keep, field):
            setattr(keep, field, getattr(extra, field))
    keep.save()
    extra.delete()
    return keep


# --- statement -----------------------------------------------------------------------------------


def supplier_statement(supplier, start, end) -> dict:
    rows = []
    bills = PurchaseOrder.objects.filter(supplier=supplier, status__in=_ARRIVED)
    for po in bills:
        rows.append(
            row(timezone.localdate(po.created_at), po.created_at, f"Bill {po.number}", added=po.total, purchase=str(po.id))
        )
    single = PurchasePayment.objects.filter(
        purchase__supplier=supplier, source=PurchasePayment.Source.MONEY, supplier_payment__isnull=True
    ).select_related("purchase")
    for part in single:
        text = f"Paid for {part.purchase.number} · {part.method}"
        rows.append(row(part.paid_at, part.created_at, text, taken=part.amount, reference=part.reference))
    for payment in SupplierPayment.objects.filter(supplier=supplier):
        extra = {"reference": payment.reference, "payment": str(payment.id)}
        if payment.kind == SupplierPayment.Kind.REFUND:
            rows.append(row(payment.paid_on, payment.created_at, f"Money back · {payment.method}", added=payment.amount, **extra))
        else:
            text = f"Paid · {payment.method}"
            if payment.advance_amount:
                text += f" (₹{payment.advance_amount} kept as advance)"
            rows.append(row(payment.paid_on, payment.created_at, text, taken=payment.amount, **extra))
    for ret in StockReturn.objects.filter(supplier=supplier, status=StockReturn.Status.CREDITED).select_related("item"):
        rows.append(
            row(timezone.localdate(ret.updated_at), ret.updated_at, f"Return · {ret.item.name}", taken=ret.credited_amount)
        )
    return {**statement(rows, start, end), **supplier_balances(supplier)}


def find_suppliers(queryset, text):
    """Search by name, phone, GSTIN or email."""
    digits = _phone(text)
    match = Q(name__icontains=text) | Q(gstin__icontains=text) | Q(email__icontains=text) | Q(contact__icontains=text)
    if len(digits) >= 4:
        match |= Q(phone__contains=digits)
    return queryset.filter(match)
