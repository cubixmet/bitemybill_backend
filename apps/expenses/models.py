from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel


class ExpenseCategory(RestaurantOwnedModel):
    """
    Two-level expense taxonomy.
    Parent (level 1): Rent, Tax, Event, Utilities…
    Child (level 2): Shop rent, GST, Birthday catering… under a parent.
    """

    name = models.CharField(max_length=80)
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="children",
    )
    sort_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # Which expense account this is booked to. Empty means it is chosen from the name.
    account = models.ForeignKey("accounting.Account", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["sort_order", "name"]
        unique_together = ("restaurant", "parent", "name")

    def __str__(self):
        if self.parent_id:
            return f"{self.parent.name} / {self.name}"
        return self.name

    def clean(self):
        if self.parent_id:
            if self.parent.restaurant_id != self.restaurant_id:
                raise ValidationError({"parent": "Parent must belong to the same restaurant"})
            if self.parent.parent_id:
                raise ValidationError({"parent": "Only two category levels are allowed"})
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({"parent": "Category cannot be its own parent"})

    @property
    def is_parent(self) -> bool:
        return self.parent_id is None

    @property
    def full_path(self) -> str:
        if self.parent_id:
            return f"{self.parent.name} / {self.name}"
        return self.name


class Expense(RestaurantOwnedModel):
    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT, related_name="expenses")
    payee = models.CharField(max_length=160)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    date = models.DateField()
    method = models.CharField(max_length=40, blank=True)
    account = models.ForeignKey("accounting.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    note = models.CharField(max_length=255, blank=True)
    receipt_name = models.CharField(max_length=160, blank=True)
    is_recurring = models.BooleanField(default=False)
    approved = models.BooleanField(default=False)


class RecurringBill(RestaurantOwnedModel):
    """A bill that comes again, such as rent or electricity. It only makes upcoming bills."""

    class Frequency(models.TextChoices):
        DAILY = "daily", "Every day"
        WEEKLY = "weekly", "Every week"
        MONTHLY = "monthly", "Every month"
        YEARLY = "yearly", "Every year"

    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT, related_name="recurring_bills")
    payee = models.CharField(max_length=160)
    # Empty when it changes each time, such as electricity.
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    frequency = models.CharField(max_length=10, choices=Frequency.choices, default=Frequency.MONTHLY)
    interval = models.PositiveSmallIntegerField(default=1)  # every 2 months, every 10 days...
    first_due = models.DateField()
    ends_on = models.DateField(null=True, blank=True)
    remind_days = models.PositiveSmallIntegerField(default=3)
    note = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    # Bills have been made up to this day.
    made_until = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["payee"]


class Bill(RestaurantOwnedModel):
    """Something the shop must pay. It is owed only after someone confirms the amount."""

    recurring = models.ForeignKey(RecurringBill, null=True, blank=True, on_delete=models.SET_NULL, related_name="bills")
    category = models.ForeignKey(ExpenseCategory, on_delete=models.PROTECT, related_name="bills")
    payee = models.CharField(max_length=160)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    bill_date = models.DateField(default=timezone.localdate)
    due_date = models.DateField()
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=255, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["due_date", "created_at"]
        indexes = [models.Index(fields=["restaurant", "due_date"])]
        constraints = [
            models.UniqueConstraint(
                fields=["recurring", "due_date"],
                condition=models.Q(recurring__isnull=False),
                name="one_bill_per_due_date",
            )
        ]

    @property
    def balance(self) -> Decimal:
        if self.cancelled_at or not self.confirmed_at:
            return Decimal("0")
        return self.amount - self.amount_paid

    @property
    def status(self) -> str:
        today = timezone.localdate()
        if self.cancelled_at:
            return "cancelled"
        if not self.confirmed_at:
            return "to_confirm" if self.due_date <= today else "upcoming"
        if self.balance <= 0:
            return "paid"
        if self.due_date < today:
            return "overdue"
        return "partial" if self.amount_paid else "unpaid"


class BillPayment(RestaurantOwnedModel):
    bill = models.ForeignKey(Bill, on_delete=models.PROTECT, related_name="payments")
    amount = models.DecimalField(max_digits=12, decimal_places=2)  # always positive
    method = models.CharField(max_length=40, default="Cash")
    account = models.ForeignKey("accounting.Account", null=True, on_delete=models.PROTECT, related_name="+")
    paid_on = models.DateField(default=timezone.localdate)
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=255, blank=True)
    # Sent by the form, so a double click is recorded once.
    request_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ["-paid_on", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="bill_payment_request_once",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="bill_payment_positive"),
        ]
