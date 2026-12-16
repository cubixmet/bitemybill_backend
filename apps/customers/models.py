from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel, TimeStampedModel


class RestaurantCustomer(RestaurantOwnedModel):
    class Source(models.TextChoices):
        ENQUIRY = "enquiry", "Enquiry"
        WALK_IN = "walk_in", "Walk-in"
        POS = "pos", "POS"
        APP = "app", "Customer app"
        ONLINE = "online", "Online ordering"
        DELIVERY = "delivery", "Delivery"
        IMPORT = "import", "Import"
        OTHER = "other", "Other"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="customer_profiles"
    )
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20, db_index=True)
    email = models.EmailField(blank=True)
    status = models.CharField(max_length=20, default="regular")
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.WALK_IN, db_index=True)
    enquiry_note = models.CharField(max_length=255, blank=True)
    enquiry_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)
    points_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    deleted_at = models.DateTimeField(null=True, blank=True)
    # May this customer eat now and pay later?
    credit_enabled = models.BooleanField(default=False)
    # A manager switched credit off for this person, so the till may not switch it on again.
    credit_blocked = models.BooleanField(default=False)
    credit_limit = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # empty: no limit
    monthly_statement = models.BooleanField(default=False)
    credit_days = models.PositiveSmallIntegerField(default=7)  # days to pay, after a statement or a bill

    class Meta:
        unique_together = ("restaurant", "phone")

    @property
    def is_app_user(self) -> bool:
        return bool(self.user_id) or self.source == self.Source.APP


class CustomerMessage(RestaurantOwnedModel):
    """Written on the Contact page of the customer app. Anybody can, so it never touches a customer's record."""

    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20)
    email = models.EmailField(blank=True)
    text = models.TextField(max_length=2000)
    answered_at = models.DateTimeField(null=True, blank=True)
    answered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Message from {self.name}"


class CustomerAddress(TimeStampedModel):
    customer = models.ForeignKey(RestaurantCustomer, on_delete=models.CASCADE, related_name="addresses")
    label = models.CharField(max_length=40, default="Home")
    line = models.CharField(max_length=255)
    landmark = models.CharField(max_length=120, blank=True)
    is_default = models.BooleanField(default=False)


class FavoriteItem(TimeStampedModel):
    customer = models.ForeignKey(RestaurantCustomer, on_delete=models.CASCADE, related_name="favorites")
    menu_item = models.ForeignKey("menu.MenuItem", on_delete=models.CASCADE)


class CustomerReceipt(RestaurantOwnedModel):
    """One amount received from a customer, shared over their unpaid bills, oldest first."""

    customer = models.ForeignKey(RestaurantCustomer, on_delete=models.PROTECT, related_name="receipts")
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
                name="customer_receipt_request_once",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="customer_receipt_positive"),
        ]


class CustomerStatement(RestaurantOwnedModel):
    """A month's account as it was sent to the customer. The figures do not change afterwards."""

    customer = models.ForeignKey(RestaurantCustomer, on_delete=models.CASCADE, related_name="statements")
    period_start = models.DateField()
    period_end = models.DateField()
    opening = models.DecimalField(max_digits=12, decimal_places=2)
    billed = models.DecimalField(max_digits=12, decimal_places=2)
    received = models.DecimalField(max_digits=12, decimal_places=2)
    closing = models.DecimalField(max_digits=12, decimal_places=2)
    due_on = models.DateField()

    class Meta:
        ordering = ["-period_start"]
        unique_together = ("customer", "period_start")
