from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel, TimeStampedModel


# A finished bill can be changed for this long. After that it is only corrected, on the record.
BILL_LOCK = timedelta(hours=24)


class DiningTable(RestaurantOwnedModel):
    class Status(models.TextChoices):
        FREE = "free", "Free"
        OCCUPIED = "occupied", "Occupied"
        BILLED = "billed", "Billed"
        RESERVED = "reserved", "Reserved"
        CLEANING = "cleaning", "Cleaning"

    code = models.CharField(max_length=20)
    zone = models.CharField(max_length=40, default="Main")
    seats = models.PositiveSmallIntegerField(default=4)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.FREE)
    join_code = models.CharField(max_length=20, blank=True)

    class Meta:
        unique_together = ("restaurant", "code")
        ordering = ["code"]


class TableSession(RestaurantOwnedModel):
    class Status(models.TextChoices):
        OPEN = "open", "Open"
        BILL_REQUESTED = "bill_requested", "Bill requested"
        CLOSED = "closed", "Closed"

    table = models.ForeignKey(DiningTable, on_delete=models.CASCADE, related_name="sessions")
    customer = models.ForeignKey(
        "customers.RestaurantCustomer", null=True, blank=True, on_delete=models.SET_NULL
    )
    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="opened_sessions"
    )
    guest_count = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    opened_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)


class Order(RestaurantOwnedModel):
    class Type(models.TextChoices):
        DINE_IN = "dine_in", "Dine-in"
        TAKEAWAY = "takeaway", "Takeaway"
        DELIVERY = "delivery", "Delivery"

    class Channel(models.TextChoices):
        POS = "pos", "POS"
        PWA = "pwa", "PWA"
        QR = "qr", "QR"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CONFIRMED = "confirmed", "Confirmed"
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Ready"
        SERVED = "served", "Served"
        OUT_FOR_DELIVERY = "out_for_delivery", "Out for delivery"
        PICKED_UP = "picked_up", "Picked up"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    class PaymentStatus(models.TextChoices):
        UNPAID = "unpaid", "Unpaid"
        PARTIAL = "partial", "Partial"
        PAID = "paid", "Paid"
        REFUNDED = "refunded", "Refunded"

    number = models.CharField(max_length=24, db_index=True)
    order_type = models.CharField(max_length=20, choices=Type.choices)
    channel = models.CharField(max_length=12, choices=Channel.choices, default=Channel.POS)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING)
    payment_status = models.CharField(max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID)
    session = models.ForeignKey(TableSession, null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    table = models.ForeignKey(DiningTable, null=True, blank=True, on_delete=models.SET_NULL)
    customer = models.ForeignKey(
        "customers.RestaurantCustomer", null=True, blank=True, on_delete=models.SET_NULL, related_name="orders"
    )
    customer_name = models.CharField(max_length=120, blank=True)
    customer_phone = models.CharField(max_length=20, blank=True)
    notes = models.TextField(blank=True)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    delivery_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    packaging_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Tax as billed: [{"rate", "taxable", "tax"}]. Kept, so a later rate change leaves old bills alone.
    tax_lines = models.JSONField(default=list, blank=True)
    tax_inclusive = models.BooleanField(default=False)
    # Money received less money given back. Always the sum of the order's payments.
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Refunded while the order stands, for example for a spoiled dish. Lowers the sale.
    returned_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    # When the bill was first settled or completed. The time to correct it freely runs from here.
    completed_at = models.DateTimeField(null=True, blank=True)
    # The customer took it on account and pays later.
    on_credit = models.BooleanField(default=False)
    # Sent by the till with a new order, so a double tap or a retry makes one order.
    request_id = models.UUIDField(null=True, blank=True)
    payment_mode = models.CharField(max_length=40, blank=True)
    placed_at = models.DateTimeField(auto_now_add=True)
    pickup_at = models.DateTimeField(null=True, blank=True)
    delivery_address = models.TextField(blank=True)

    class Meta:
        ordering = ["-placed_at"]
        indexes = [
            models.Index(fields=["restaurant", "status"]),
            models.Index(fields=["restaurant", "placed_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="order_request_once",
            )
        ]

    @property
    def locks_at(self):
        """When this bill closes for changes, by the server's clock. Nothing while it is still open."""
        settled = self.payment_status in (self.PaymentStatus.PAID, self.PaymentStatus.REFUNDED) or self.on_credit
        done = settled or self.status in (self.Status.COMPLETED, self.Status.CANCELLED)
        # Bills older than `completed_at` count from the day they were made.
        start = self.completed_at or (self.placed_at if done else None)
        return start + BILL_LOCK if start else None

    @property
    def locked(self) -> bool:
        return bool(self.locks_at and timezone.now() >= self.locks_at)

    @property
    def amount_due(self):
        """What the customer owes in all. Nothing once the order is cancelled."""
        return Decimal("0") if self.status == self.Status.CANCELLED else self.total - self.returned_amount

    @property
    def balance(self):
        return max(self.amount_due - self.amount_paid, Decimal("0"))

    @property
    def refund_due(self):
        return max(self.amount_paid - self.amount_due, Decimal("0"))


class OrderPayment(RestaurantOwnedModel):
    """One amount received from a customer, or given back. A bill can have several."""

    class Kind(models.TextChoices):
        PAYMENT = "payment", "Payment"
        REFUND = "refund", "Refund"

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="payments")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PAYMENT)
    method = models.CharField(max_length=40)
    account = models.ForeignKey("accounting.Account", null=True, on_delete=models.PROTECT, related_name="+")
    amount = models.DecimalField(max_digits=12, decimal_places=2)  # always positive
    # A refund that lowers the sale, rather than one that pays back a cancelled order.
    lowers_sale = models.BooleanField(default=False)
    paid_on = models.DateField(default=timezone.localdate)
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=255, blank=True)
    # Set when one amount settled several bills. The books then show that one amount.
    receipt = models.ForeignKey(
        "customers.CustomerReceipt", null=True, blank=True, on_delete=models.PROTECT, related_name="payments"
    )
    # Set when the bill was paid from food the customer bought ahead. No money moves then.
    subscription = models.ForeignKey(
        "meal_plans.MealSubscription", null=True, blank=True, on_delete=models.PROTECT, related_name="uses"
    )
    meals = models.PositiveSmallIntegerField(default=0)
    # Sent by the form with a number for each line, so a double click is recorded once.
    request_id = models.UUIDField(null=True, blank=True)
    line_no = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["created_at", "line_no"]
        indexes = [models.Index(fields=["restaurant", "paid_on"])]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id", "line_no"],
                condition=models.Q(request_id__isnull=False),
                name="order_payment_request_once",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="order_payment_positive"),
        ]


class LiveItems(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(quantity__gt=0)


class OrderItem(TimeStampedModel):
    class StockStatus(models.TextChoices):
        PENDING = "pending", "Not taken yet"
        DEDUCTED = "deducted", "Taken from stock"
        NOT_TRACKED = "not_tracked", "Dish is not linked to stock"
        RETURNED = "returned", "Put back"
        WASTED = "wasted", "Wasted"

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    menu_item = models.ForeignKey("menu.MenuItem", null=True, on_delete=models.SET_NULL)
    name = models.CharField(max_length=160)  # with the size chosen: "Biriyani (Half)"
    variant = models.CharField(max_length=80, blank=True, default="")
    # How much of the dish's recipe or stock one of these uses.
    portion = models.DecimalField(max_digits=8, decimal_places=3, default=1)
    quantity = models.DecimalField(max_digits=10, decimal_places=3, default=1)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    hsn_code = models.CharField(max_length=10, blank=True, default="")
    notes = models.CharField(max_length=255, blank=True)
    station = models.CharField(max_length=40, blank=True)
    kitchen_status = models.CharField(max_length=20, default="queued")
    # What a combo contained when it was sold: [{"menu_item", "name", "quantity", "price", "station"}]
    components = models.JSONField(default=list, blank=True)
    stock_status = models.CharField(max_length=16, choices=StockStatus.choices, default=StockStatus.PENDING)
    # Food cost of the whole line when it was sold. Empty when it was not known.
    food_cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # This line's part of the bill's discount. For reports and staff, never printed on the bill.
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    # A line taken off a bill stays with quantity 0, because its stock movements point to it.
    objects = LiveItems()
    every = models.Manager()


class OrderEdit(RestaurantOwnedModel):
    """One change to a bill after it was made: who, when, why, and the bill before and after."""

    class Kind(models.TextChoices):
        EDIT = "edit", "Bill edited"
        # Made after the bill was locked. The lines of the bill stay as they were sold.
        REFUND = "refund", "Money given back"
        CANCEL = "cancel", "Bill reversed"

    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.EDIT)
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="edits")
    reason = models.CharField(max_length=255)
    changes = models.JSONField(default=list)  # ["Tea: 2 → 1", …]
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    total_before = models.DecimalField(max_digits=12, decimal_places=2)
    total_after = models.DecimalField(max_digits=12, decimal_places=2)
    request_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="order_edit_request_once",
            )
        ]


class OrderItemModifier(TimeStampedModel):
    item = models.ForeignKey(OrderItem, on_delete=models.CASCADE, related_name="modifiers")
    name = models.CharField(max_length=80)
    price = models.DecimalField(max_digits=12, decimal_places=2, default=0)


class KitchenTicket(RestaurantOwnedModel):
    class Stage(models.TextChoices):
        NEW = "new", "New"
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Ready"
        COMPLETED = "completed", "Completed"

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="tickets")
    stage = models.CharField(max_length=20, choices=Stage.choices, default=Stage.NEW)
    priority = models.CharField(max_length=12, default="normal")
    sla_minutes = models.PositiveIntegerField(default=18)
    note = models.CharField(max_length=255, blank=True)


class KitchenTicketItem(TimeStampedModel):
    class Stage(models.TextChoices):
        QUEUED = "queued", "Queued"
        READY = "ready", "Ready"

    ticket = models.ForeignKey(KitchenTicket, on_delete=models.CASCADE, related_name="lines")
    order_item = models.ForeignKey(OrderItem, on_delete=models.CASCADE)
    # The dish to cook. For a combo it is the part, so each part finds its own printer.
    menu_item = models.ForeignKey("menu.MenuItem", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    name = models.CharField(max_length=160)
    quantity = models.DecimalField(max_digits=10, decimal_places=3)
    station = models.CharField(max_length=40, blank=True)
    instructions = models.CharField(max_length=255, blank=True)
    stage = models.CharField(max_length=20, choices=Stage.choices, default=Stage.QUEUED)
