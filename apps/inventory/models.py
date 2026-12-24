from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel, TimeStampedModel


class Unit(TimeStampedModel):
    code = models.CharField(max_length=16, unique=True)
    name = models.CharField(max_length=40)
    kind = models.CharField(max_length=20, default="count")  # mass, volume, count
    to_base = models.DecimalField(max_digits=14, decimal_places=6, default=1)


class InventoryItem(RestaurantOwnedModel):
    name = models.CharField(max_length=160)
    sku = models.CharField(max_length=40, blank=True)
    category = models.CharField(max_length=80, blank=True)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    minimum = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    # Latest purchase unit cost (updated on receive); history lives on PurchaseItem / ledger.
    # Six places, because a gram can cost a fraction of a paisa. Zero means "not known yet".
    cost = models.DecimalField(max_digits=16, decimal_places=6, default=0)
    supplier_name = models.CharField(max_length=160, blank=True)
    expiry = models.DateField(null=True, blank=True)
    # Typical process wastage when preparing this item (e.g. fruit peel / shell).
    process_waste_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    process_waste_note = models.CharField(max_length=80, blank=True, default="")
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "name"],
                condition=models.Q(deleted_at__isnull=True),
                name="inventory_item_name_in_use",
            )
        ]


class ItemUnit(TimeStampedModel):
    """A pack or custom unit for one item, such as 1 bag = 25 kg."""

    item = models.ForeignKey(InventoryItem, on_delete=models.CASCADE, related_name="packs")
    code = models.CharField(max_length=16)
    factor = models.DecimalField(max_digits=16, decimal_places=6)  # stock units in one pack

    class Meta:
        unique_together = ("item", "code")
        ordering = ["code"]


class InventoryLedger(RestaurantOwnedModel):
    class Type(models.TextChoices):
        OPENING = "opening", "Opening Stock"
        PURCHASE = "purchase", "Purchase"
        PRODUCTION_CONSUMPTION = "production_consumption", "Production Consumption"
        SALES_CONSUMPTION = "sales_consumption", "Sales Consumption"
        RETURN = "return", "Return"
        ADJUSTMENT = "adjustment", "Adjustment"
        WASTE = "waste", "Waste"
        SALE_CANCELLED = "sale_cancelled", "Sale Cancelled"
        STOCK_IN = "stock_in", "Stock In"
        STOCK_OUT = "stock_out", "Stock Out"
        # No quantity. The stock on hand is worth more or less because its price changed.
        COST_CHANGE = "cost_change", "Price Change"

    class WasteKind(models.TextChoices):
        PROCESS = "process", "Process (peel / trim)"
        LOSS = "loss", "Food loss (leftover / expired)"

    class WasteReason(models.TextChoices):
        # Process / prep wastage
        PEEL = "peel", "Peel"
        SHELL = "shell", "Shell"
        TRIMMING = "trimming", "Trimming"
        BONE = "bone", "Bone / fat"
        DRIP = "drip", "Drip / juice loss"
        OTHER_PROCESS = "other_process", "Other process"
        # Food loss
        LEFTOVER = "leftover", "Leftover / unsold"
        EXPIRED = "expired", "Expired"
        SPOILED = "spoiled", "Spoiled / rotten"
        DAMAGED = "damaged", "Damaged"
        BURNT = "burnt", "Burnt / overcooked"
        CANCELLED_ORDER = "cancelled_order", "Order cancelled after cooking"
        OTHER_LOSS = "other_loss", "Other loss"

    PROCESS_REASONS = {
        WasteReason.PEEL,
        WasteReason.SHELL,
        WasteReason.TRIMMING,
        WasteReason.BONE,
        WasteReason.DRIP,
        WasteReason.OTHER_PROCESS,
    }
    LOSS_REASONS = {
        WasteReason.LEFTOVER,
        WasteReason.EXPIRED,
        WasteReason.SPOILED,
        WasteReason.DAMAGED,
        WasteReason.BURNT,
        WasteReason.CANCELLED_ORDER,
        WasteReason.OTHER_LOSS,
    }

    item = models.ForeignKey(InventoryItem, on_delete=models.CASCADE, related_name="ledger")
    entry_type = models.CharField(max_length=32, choices=Type.choices)
    quantity = models.DecimalField(max_digits=14, decimal_places=4)  # signed
    balance_after = models.DecimalField(max_digits=14, decimal_places=4)
    # Cost of one stock unit at the time of this movement. Empty means the cost was not known.
    unit_cost = models.DecimalField(max_digits=16, decimal_places=6, null=True, blank=True)
    # quantity × unit_cost, always positive.
    # Value of the movement, without a sign. Signed only where the quantity is zero.
    amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=255, blank=True)
    # The record that caused this movement, e.g. ("order_item", its id).
    source_type = models.CharField(max_length=24, blank=True, default="")
    source_id = models.UUIDField(null=True, blank=True)
    # Sent by the screen, so the same form submitted twice moves stock once.
    request_id = models.UUIDField(null=True, blank=True)
    occurred_on = models.DateField(default=timezone.localdate)
    responsible = models.CharField(max_length=120, blank=True, default="")
    # Populated for entry_type=waste
    waste_kind = models.CharField(max_length=16, choices=WasteKind.choices, blank=True, default="")
    waste_reason = models.CharField(max_length=24, choices=WasteReason.choices, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["restaurant", "item", "created_at"]),
            models.Index(fields=["restaurant", "entry_type", "waste_kind"]),
            models.Index(fields=["restaurant", "entry_type", "occurred_on"]),
            models.Index(fields=["source_type", "source_id"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="inventory_ledger_request_once",
            )
        ]


class WasteEntry(RestaurantOwnedModel):
    """Waste someone reported. Stock changes only when somebody else approves it."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    item = models.ForeignKey(InventoryItem, on_delete=models.PROTECT, related_name="waste_entries")
    quantity = models.DecimalField(max_digits=14, decimal_places=4)  # as it was typed, in `unit_code`
    unit_code = models.CharField(max_length=16)
    stock_quantity = models.DecimalField(max_digits=14, decimal_places=4)  # the same in the item's stock unit
    waste_kind = models.CharField(max_length=16, choices=InventoryLedger.WasteKind.choices)
    waste_reason = models.CharField(max_length=24, choices=InventoryLedger.WasteReason.choices)
    note = models.CharField(max_length=255, blank=True)
    reference = models.CharField(max_length=80, blank=True)
    occurred_on = models.DateField(default=timezone.localdate)
    responsible = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=255, blank=True)
    # Set for food left over from a batch, which lowers what the batch made as well.
    batch = models.ForeignKey(
        "production.ProductionBatch", null=True, blank=True, on_delete=models.CASCADE, related_name="waste_entries"
    )
    # The stock movement the approval made.
    movement = models.OneToOneField(
        InventoryLedger, null=True, blank=True, on_delete=models.SET_NULL, related_name="waste_entry"
    )
    request_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["restaurant", "status", "-created_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="waste_entry_request_once",
            )
        ]


class Supplier(RestaurantOwnedModel):
    name = models.CharField(max_length=160)
    contact = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    payment_terms = models.CharField(max_length=40, blank=True, default="Net 15")
    gstin = models.CharField(max_length=15, blank=True, default="")

    def outstanding_balance(self) -> Decimal:
        # Annotated list views set outstanding_total to avoid N+1.
        annotated = getattr(self, "outstanding_total", None)
        if annotated is not None:
            return Decimal(annotated or 0)
        qs = self.purchase_orders.exclude(status=PurchaseOrder.Status.CANCELLED).exclude(
            payment_status=PurchaseOrder.PaymentStatus.PAID
        )
        total = Decimal("0")
        for po in qs.only("total", "amount_paid", "returned_amount"):
            total += po.pending_amount
        return total


class PurchaseOrder(RestaurantOwnedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ORDERED = "ordered", "Ordered"
        RECEIVED = "received", "Received"
        CANCELLED = "cancelled", "Cancelled"
        # Legacy — treat as received + paid when encountered
        PAID = "paid", "Paid"

    class PaymentStatus(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        PARTIAL = "partial", "Partial"
        PAID = "paid", "Paid"

    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="purchase_orders")
    number = models.CharField(max_length=32)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ORDERED)
    # Credit by default: goods received, money owed until settlements cover total.
    is_credit = models.BooleanField(default=True)
    payment_status = models.CharField(
        max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Credit from goods sent back, which lowers what is still owed.
    returned_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax_rate = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    # Decided when the goods arrive, so a later settings change leaves this bill alone.
    tax_claimed = models.BooleanField(default=False)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    due_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)

    @property
    def pending_amount(self) -> Decimal:
        pending = Decimal(self.total or 0) - Decimal(self.amount_paid or 0) - Decimal(self.returned_amount or 0)
        return pending if pending > 0 else Decimal("0")

    def refresh_payment_status(self, save=True):
        paid = Decimal(self.amount_paid or 0)
        total = Decimal(self.total or 0) - Decimal(self.returned_amount or 0)
        if total <= 0 and self.returned_amount:
            self.payment_status = self.PaymentStatus.PAID
        elif paid <= 0:
            self.payment_status = self.PaymentStatus.UNPAID
        elif total > 0 and paid >= total:
            self.payment_status = self.PaymentStatus.PAID
        else:
            self.payment_status = self.PaymentStatus.PARTIAL
        if save:
            self.save(update_fields=["payment_status", "amount_paid", "updated_at"])

    def recompute_total(self, save=True):
        subtotal = Decimal("0")
        for line in self.lines.all():
            subtotal += Decimal(line.quantity) * Decimal(line.unit_cost)
        tax = (subtotal * Decimal(self.tax_rate or 0) / Decimal("100")).quantize(Decimal("0.01"))
        self.total = (subtotal + tax).quantize(Decimal("0.01"))
        if save:
            self.save(update_fields=["total", "updated_at"])
            self.refresh_payment_status(save=True)
        return self.total


class PurchaseItem(TimeStampedModel):
    purchase = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="lines")
    item = models.ForeignKey(InventoryItem, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=14, decimal_places=4)
    # Price of one unit as bought (e.g. ₹100/kg when 5 kg = ₹500, or ₹1,250 per 25 kg bag).
    unit_cost = models.DecimalField(max_digits=16, decimal_places=6)
    # Unit on the bill. Blank means the item's stock unit.
    unit_code = models.CharField(max_length=16, blank=True, default="")
    # Stock units in one purchase unit, fixed when the line is saved.
    factor = models.DecimalField(max_digits=16, decimal_places=6, default=1)
    received_qty = models.DecimalField(max_digits=14, decimal_places=4, default=0)

    @property
    def line_amount(self) -> Decimal:
        return (Decimal(self.quantity) * Decimal(self.unit_cost)).quantize(Decimal("0.01"))


class PurchasePayment(RestaurantOwnedModel):
    """Partial or full settlement against a credit (or unpaid) purchase."""

    class Source(models.TextChoices):
        MONEY = "money", "Money"
        ADVANCE = "advance", "Advance paid earlier"
        CREDIT = "credit", "Credit for returned goods"

    purchase = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="payments")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=40, blank=True, default="cash")
    account = models.ForeignKey("accounting.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    paid_at = models.DateField()
    note = models.CharField(max_length=255, blank=True)
    reference = models.CharField(max_length=80, blank=True)
    # Only "money" leaves an account. The others use what the supplier already holds.
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.MONEY)
    supplier_payment = models.ForeignKey(
        "SupplierPayment", null=True, blank=True, on_delete=models.PROTECT, related_name="allocations"
    )
    # Sent by the form, so a double click is recorded once.
    request_id = models.UUIDField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="purchase_payment_once_per_request",
            )
        ]


class SupplierPayment(RestaurantOwnedModel):
    """One payment to a supplier, shared over any number of bills. The rest is an advance."""

    class Kind(models.TextChoices):
        PAYMENT = "payment", "Payment"
        REFUND = "refund", "Money back from the supplier"

    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="money")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PAYMENT)
    amount = models.DecimalField(max_digits=12, decimal_places=2)  # always positive
    method = models.CharField(max_length=40, default="Cash")
    account = models.ForeignKey("accounting.Account", null=True, on_delete=models.PROTECT, related_name="+")
    paid_on = models.DateField(default=timezone.localdate)
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=255, blank=True)
    # Sent by the form, so a double click is recorded once.
    request_id = models.UUIDField(null=True, blank=True)
    # The part added to the advance, or on a refund the part taken out of it.
    advance_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    class Meta:
        ordering = ["-paid_on", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="supplier_payment_request_once",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="supplier_payment_positive"),
        ]


class StockReturn(RestaurantOwnedModel):
    """Goods sent back to a supplier.

    Approving takes the goods out of stock. Crediting lowers what is owed to the supplier.
    """

    class Status(models.TextChoices):
        OPEN = "open", "Pending"
        APPROVED = "approved", "Approved"
        CREDITED = "credited", "Credited"
        REJECTED = "rejected", "Rejected"

    supplier = models.ForeignKey(Supplier, null=True, on_delete=models.SET_NULL)
    purchase = models.ForeignKey(
        PurchaseOrder, null=True, blank=True, on_delete=models.PROTECT, related_name="returns"
    )
    item = models.ForeignKey(InventoryItem, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=14, decimal_places=4)  # in the item's stock unit
    reason = models.CharField(max_length=255, blank=True)
    note = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    # What the supplier should credit, including the tax on the bill.
    value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    credited_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Part of the credit left over because the bill was already paid.
    unused_credit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
