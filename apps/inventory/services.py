from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from apps.accounting import books
from apps.accounting.forms import already_saved
from apps.inventory.models import (
    InventoryItem,
    InventoryLedger,
    PurchaseItem,
    PurchaseOrder,
    PurchasePayment,
    StockReturn,
)
from apps.inventory.units import UnitBook
from apps.notifications.services import notify

QTY = Decimal("0.0001")
MONEY = Decimal("0.01")
UNIT_COST = Decimal("0.000001")


def lock_items(items):
    """Lock several items in one fixed order, so two orders sharing items cannot deadlock."""
    ids = {item.pk for item in items}
    list(InventoryItem.objects.select_for_update(no_key=True).filter(pk__in=ids).order_by("pk"))


def _alert_if_short(item, before, after):
    """Tell the staff once, at the moment stock crosses its limit."""
    unit = item.unit.code
    if before >= 0 > after:
        title, kind = f"{item.name} is short", "stock_short"
        body = f"Sales used more than the stock on record. Stock now shows {after.normalize():f} {unit}."
    elif item.minimum > 0 and before > item.minimum >= after:
        title, kind = f"{item.name} is running low", "stock_low"
        body = f"{after.normalize():f} {unit} left. The minimum is {item.minimum.normalize():f} {unit}."
    else:
        return
    notify(item.restaurant, kind, title, body)


def _infer_waste_meta(*, waste_kind="", waste_reason="", note=""):
    """Normalize waste classification for ledger rows."""
    kind = (waste_kind or "").strip()
    reason = (waste_reason or "").strip()
    note_l = (note or "").lower()

    if not reason:
        for code, _label in InventoryLedger.WasteReason.choices:
            if code.replace("_", " ") in note_l or code in note_l:
                reason = code
                break
        if not reason:
            if any(w in note_l for w in ("peel", "shell", "trim", "bone", "drip", "recipe wastage")):
                reason = InventoryLedger.WasteReason.OTHER_PROCESS
            elif any(w in note_l for w in ("leftover", "balance", "unsold", "expired", "spoil", "rotten")):
                reason = InventoryLedger.WasteReason.LEFTOVER if "leftover" in note_l or "balance" in note_l else (
                    InventoryLedger.WasteReason.EXPIRED if "expir" in note_l else InventoryLedger.WasteReason.SPOILED
                )

    if not kind and reason:
        if reason in InventoryLedger.PROCESS_REASONS:
            kind = InventoryLedger.WasteKind.PROCESS
        elif reason in InventoryLedger.LOSS_REASONS:
            kind = InventoryLedger.WasteKind.LOSS

    if kind and reason:
        if kind == InventoryLedger.WasteKind.PROCESS and reason not in InventoryLedger.PROCESS_REASONS:
            raise ValueError("Process wastage needs a peel / shell / trim style reason")
        if kind == InventoryLedger.WasteKind.LOSS and reason not in InventoryLedger.LOSS_REASONS:
            raise ValueError("Food-loss wastage needs leftover / expired / spoiled style reason")

    return kind, reason


def waste_meta(waste_kind, waste_reason, note="") -> tuple[str, str]:
    kind, reason = _infer_waste_meta(waste_kind=waste_kind, waste_reason=waste_reason, note=note)
    if not kind or not reason:
        raise ValueError("Choose wastage type and reason")
    if reason not in InventoryLedger.WasteReason.values or kind not in InventoryLedger.WasteKind.values:
        raise ValueError("Choose wastage type and reason")
    return kind, reason


def _change_value(item, change, *, entry_type, user, source, note=""):
    """Record that the stock on hand is worth more or less, without any of it moving."""
    change = change.quantize(MONEY, ROUND_HALF_UP)
    if not change:
        return None
    return InventoryLedger.objects.create(
        restaurant=item.restaurant,
        item=item,
        entry_type=entry_type,
        quantity=Decimal("0"),
        balance_after=item.quantity,
        unit_cost=item.cost or None,
        amount=change,
        note=note,
        created_by=user,
        source_type=source._meta.model_name if source is not None else "",
        source_id=source.pk if source is not None else None,
    )


@transaction.atomic
def set_item_cost(item, cost, *, user=None, source=None):
    """Change an item's cost, and the value of the stock already on hand with it."""
    InventoryItem.objects.select_for_update(no_key=True).get(pk=item.pk)
    item.refresh_from_db(fields=["quantity", "cost"])
    old, item.cost = item.cost, Decimal(cost).quantize(UNIT_COST, ROUND_HALF_UP)
    if item.cost == old:
        return
    item.save(update_fields=["cost", "updated_at"])
    first_cost = not old and item.quantity > 0
    row = _change_value(
        item,
        item.quantity * (item.cost - old),
        entry_type=InventoryLedger.Type.OPENING if first_cost else InventoryLedger.Type.COST_CHANGE,
        user=user,
        source=source,
        note=f"Cost changed from ₹{old.normalize():f} to ₹{item.cost.normalize():f}",
    )
    if row and source is None:
        books.post("stock", row, user)


@transaction.atomic
def post_ledger(
    *,
    restaurant,
    item: InventoryItem,
    entry_type: str,
    quantity: Decimal,
    user=None,
    reference="",
    note="",
    unit_cost=None,
    amount=None,
    waste_kind="",
    waste_reason="",
    source=None,
    request_id=None,
    occurred_on=None,
    responsible="",
    allow_negative=False,
    alert=True,
):
    """quantity is signed in the item's stock unit.

    Every movement keeps the item's cost at that moment. `source` is the record that
    caused it. Repeating a `request_id` returns the first entry and moves nothing.

    The item row is locked and re-read, so two people moving the same stock at the
    same moment cannot overwrite each other.
    """
    quantity = Decimal(quantity).quantize(QTY, ROUND_HALF_UP)
    if not quantity and source is None:
        raise ValueError("That quantity is too small to record")
    InventoryItem.objects.select_for_update(no_key=True).get(pk=item.pk)
    if request_id:
        earlier = InventoryLedger.objects.filter(restaurant=restaurant, request_id=request_id).first()
        if earlier:
            return earlier
    item.refresh_from_db(fields=["quantity", "cost"])
    before = item.quantity
    new_qty = before + quantity
    if quantity < 0 and new_qty < 0 and not allow_negative:
        raise ValueError(f"Insufficient stock for {item.name}")
    item.quantity = new_qty
    item.save(update_fields=["quantity", "updated_at"])
    if alert:
        _alert_if_short(item, before, new_qty)
    uc = Decimal(unit_cost if unit_cost is not None else item.cost).quantize(UNIT_COST) or None
    amt = Decimal(amount) if amount is not None else None
    if amt is None and uc is not None:
        amt = (abs(quantity) * uc).quantize(Decimal("0.01"))

    kind = ""
    reason = ""
    if entry_type == InventoryLedger.Type.WASTE:
        kind, reason = _infer_waste_meta(waste_kind=waste_kind, waste_reason=waste_reason, note=note)
        if not kind:
            kind = InventoryLedger.WasteKind.LOSS
        if not reason:
            reason = (
                InventoryLedger.WasteReason.OTHER_PROCESS
                if kind == InventoryLedger.WasteKind.PROCESS
                else InventoryLedger.WasteReason.OTHER_LOSS
            )

    row = InventoryLedger.objects.create(
        restaurant=restaurant,
        item=item,
        entry_type=entry_type,
        quantity=quantity,
        balance_after=item.quantity,
        unit_cost=uc,
        amount=amt,
        reference=reference,
        note=note,
        waste_kind=kind,
        waste_reason=reason,
        created_by=user,
        source_type=source._meta.model_name if source is not None else "",
        source_id=source.pk if source is not None else None,
        request_id=request_id,
        occurred_on=occurred_on or timezone.localdate(),
        responsible=responsible,
    )
    if (uc or 0) != item.cost:
        # It came in or went back at another price. Stock is always valued at the item's cost.
        moved = (amt or Decimal("0")) * (-1 if quantity < 0 else 1)
        _change_value(
            item,
            quantity * item.cost - moved,
            entry_type=InventoryLedger.Type.COST_CHANGE,
            user=user,
            source=source,
            note="Difference from the current cost",
        )
    if source is None:
        books.post("stock", row, user)
    return row


@transaction.atomic
def record_waste(
    *,
    restaurant,
    item: InventoryItem,
    quantity: Decimal,
    waste_kind: str,
    waste_reason: str,
    user=None,
    note="",
    reference="",
    request_id=None,
    occurred_on=None,
    responsible="",
):
    """Deduct stock as wastage (quantity is positive amount wasted)."""
    qty = abs(Decimal(quantity))
    if qty <= 0:
        raise ValueError("Wastage quantity must be greater than zero")
    kind, reason = waste_meta(waste_kind, waste_reason, note)
    label = dict(InventoryLedger.WasteReason.choices).get(reason, reason)
    kind_label = dict(InventoryLedger.WasteKind.choices).get(kind, kind)
    composed = note.strip() or f"{kind_label} · {label}"
    return post_ledger(
        restaurant=restaurant,
        item=item,
        entry_type=InventoryLedger.Type.WASTE,
        quantity=-qty,
        user=user,
        reference=reference,
        note=composed,
        waste_kind=kind,
        waste_reason=reason,
        request_id=request_id,
        occurred_on=occurred_on,
        responsible=responsible,
    )


def _lock_purchase(po: PurchaseOrder):
    """Make a second click or a second person wait, then see what the first one did."""
    PurchaseOrder.objects.select_for_update(no_key=True).get(pk=po.pk)
    po.refresh_from_db(fields=["status", "payment_status", "amount_paid", "returned_amount", "total"])
    getattr(po, "_prefetched_objects_cache", {}).clear()


@transaction.atomic
def receive_purchase(po: PurchaseOrder, *, user=None):
    """
    Receive all outstanding line qty into inventory.
    Records unit_cost + line amount on the ledger so purchase price history is visible
    (e.g. 5 kg sugar @ ₹100 = ₹500).
    Updates InventoryItem.cost to this purchase's unit_cost (latest price).
    """
    _lock_purchase(po)
    if po.status == PurchaseOrder.Status.CANCELLED:
        raise ValueError("Cannot receive a cancelled purchase")
    if po.status == PurchaseOrder.Status.RECEIVED and all(
        Decimal(l.received_qty or 0) >= Decimal(l.quantity) for l in po.lines.all()
    ):
        raise ValueError("Purchase already fully received")

    any_received = False
    # Same order every time, so two receipts that share items cannot deadlock.
    for line in po.lines.select_related("item", "item__unit").order_by("item_id", "id"):
        remaining = Decimal(line.quantity) - Decimal(line.received_qty or 0)
        if remaining <= 0:
            continue
        line_amount = (remaining * line.unit_cost).quantize(MONEY)
        # Bought in bags, kept in kg: stock and cost are stored per stock unit.
        unit_cost = (line.unit_cost / line.factor).quantize(UNIT_COST)
        bought_in = line.unit_code or line.item.unit.code
        # The latest price becomes the item's cost. A free sample must not wipe out the known cost.
        if unit_cost:
            set_item_cost(line.item, unit_cost, user=user, source=line)
        post_ledger(
            restaurant=po.restaurant,
            item=line.item,
            entry_type=InventoryLedger.Type.PURCHASE,
            quantity=remaining * line.factor,
            user=user,
            reference=po.number,
            note=f"PO {po.number} · {remaining.normalize():f} {bought_in} "
            f"@ ₹{line.unit_cost.normalize():f} = ₹{line_amount}",
            unit_cost=unit_cost,
            amount=line_amount,
            source=line,
        )
        if po.supplier_id and not line.item.supplier_name:
            line.item.supplier_name = po.supplier.name
            line.item.save(update_fields=["supplier_name", "updated_at"])
        line.received_qty = Decimal(line.received_qty or 0) + remaining
        line.save(update_fields=["received_qty", "updated_at"])
        any_received = True

    if not any_received:
        raise ValueError("Nothing left to receive on this purchase")

    settings = getattr(po.restaurant, "settings", None)
    po.tax_claimed = bool(settings and settings.tax_enabled and settings.claim_input_tax)
    po.status = PurchaseOrder.Status.RECEIVED
    po.save(update_fields=["status", "tax_claimed", "updated_at"])
    books.post("purchase", po, user)
    # Cash purchase: settle full amount on receive when not bought on credit
    if not po.is_credit and po.payment_status != PurchaseOrder.PaymentStatus.PAID and po.pending_amount > 0:
        settle_purchase(
            po,
            amount=po.pending_amount,
            method="cash",
            paid_at=timezone.localdate(),
            note="Paid on delivery",
            user=user,
        )
    return po


@transaction.atomic
def settle_purchase(
    po: PurchaseOrder,
    *,
    amount,
    method="cash",
    account=None,
    paid_at=None,
    note="",
    reference="",
    user=None,
    request_id=None,
):
    """
    Record a full or partial payment against a purchase (credit settlement).
    Pending to pay = total − amount_paid.
    """
    _lock_purchase(po)
    earlier = already_saved(PurchasePayment, po.restaurant, request_id, purchase_id=po.pk)
    if earlier:
        return earlier
    if po.status == PurchaseOrder.Status.CANCELLED:
        raise ValueError("Cannot settle a cancelled purchase")
    pay = Decimal(amount)
    if pay <= 0:
        raise ValueError("Payment amount must be greater than zero")
    pending = po.pending_amount
    if pending <= 0:
        raise ValueError("Purchase is already fully paid")
    if pay > pending:
        pay = pending

    payment = PurchasePayment.objects.create(
        restaurant=po.restaurant,
        purchase=po,
        amount=pay,
        method=method or "cash",
        account=books.payment_account(po.restaurant, method, account),
        paid_at=paid_at or timezone.localdate(),
        note=note or "",
        reference=reference or "",
        created_by=user,
        request_id=request_id,
    )
    po.amount_paid = Decimal(po.amount_paid or 0) + pay
    po.refresh_payment_status(save=True)
    payment.refresh_from_db(fields=["paid_at"])  # it may have arrived as text
    books.post("purchasepayment", payment, user)
    return payment


def returnable_quantity(purchase, item) -> Decimal:
    """Stock units of this item received on this bill and not already being returned."""
    received = sum(
        (line.received_qty * line.factor for line in PurchaseItem.objects.filter(purchase=purchase, item=item)),
        Decimal("0"),
    )
    returns = StockReturn.objects.filter(purchase=purchase, item=item).exclude(status=StockReturn.Status.REJECTED)
    return received - sum((r.quantity for r in returns), Decimal("0"))


@transaction.atomic
def create_return(*, restaurant, user, item, quantity, unit_code="", purchase=None, supplier=None, reason="", note=""):
    quantity = UnitBook().convert(quantity, unit_code, item).quantize(QTY)
    if quantity <= 0:
        raise ValueError("Enter a quantity greater than zero")
    if purchase:
        _lock_purchase(purchase)
        supplier = purchase.supplier
        left = returnable_quantity(purchase, item)
        if quantity > left:
            raise ValueError(f"Only {max(left, Decimal(0)).normalize():f} {item.unit.code} can be returned on this bill")
        lines = list(PurchaseItem.objects.filter(purchase=purchase, item=item, received_qty__gt=0))
        bought = sum((l.received_qty * l.factor for l in lines), Decimal("0"))
        unit_cost = sum((l.received_qty * l.unit_cost for l in lines), Decimal("0")) / bought
        value = quantity * unit_cost * (1 + purchase.tax_rate / 100)
    elif supplier:
        value = quantity * item.cost
    else:
        raise ValueError("Choose the supplier or the purchase bill")
    return StockReturn.objects.create(
        restaurant=restaurant,
        created_by=user,
        supplier=supplier,
        purchase=purchase,
        item=item,
        quantity=quantity,
        reason=reason,
        note=note,
        value=value.quantize(MONEY),
    )


def _lock_return(ret, *expected):
    StockReturn.objects.select_for_update(no_key=True, of=("self",)).get(pk=ret.pk)
    ret.refresh_from_db(fields=["status"])
    if ret.status not in expected:
        raise ValueError(f"This return is already {ret.get_status_display().lower()}")


@transaction.atomic
def approve_return(ret: StockReturn, *, user=None):
    """The goods leave the store."""
    _lock_return(ret, StockReturn.Status.OPEN)
    post_ledger(
        restaurant=ret.restaurant,
        item=ret.item,
        entry_type=InventoryLedger.Type.RETURN,
        quantity=-ret.quantity,
        user=user,
        reference=ret.purchase.number if ret.purchase else "",
        note=f"Returned to {ret.supplier.name if ret.supplier else 'supplier'} · {ret.reason}"[:255],
        source=ret,
    )
    ret.status = StockReturn.Status.APPROVED
    ret.resolved_by = user
    ret.save(update_fields=["status", "resolved_by", "updated_at"])
    books.post("return", ret, user)
    return ret


@transaction.atomic
def reject_return(ret: StockReturn, *, user=None):
    """Only before the goods leave. After that the stock has already moved."""
    _lock_return(ret, StockReturn.Status.OPEN)
    ret.status = StockReturn.Status.REJECTED
    ret.resolved_by = user
    ret.save(update_fields=["status", "resolved_by", "updated_at"])
    return ret


@transaction.atomic
def credit_return(ret: StockReturn, *, amount=None, user=None):
    """The supplier agreed the credit. It lowers the bill; anything left over is kept as credit."""
    _lock_return(ret, StockReturn.Status.APPROVED)
    amount = Decimal(ret.value if amount is None else amount).quantize(MONEY)
    if amount <= 0:
        raise ValueError("Enter the amount the supplier credited")
    used = Decimal("0")
    if ret.purchase_id:
        po = ret.purchase
        _lock_purchase(po)
        used = min(amount, po.pending_amount)
        po.returned_amount += used
        po.save(update_fields=["returned_amount", "updated_at"])
        po.refresh_payment_status()
    ret.credited_amount = amount
    ret.unused_credit = amount - used
    ret.status = StockReturn.Status.CREDITED
    ret.resolved_by = user
    ret.save(update_fields=["credited_amount", "unused_credit", "status", "resolved_by", "updated_at"])
    books.post("return", ret, user)
    return ret
