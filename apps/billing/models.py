from django.conf import settings
from django.db import models

from apps.common.models import TimeStampedModel


class CatalogModule(TimeStampedModel):
    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=120)
    group = models.CharField(max_length=40, blank=True)
    description = models.TextField(blank=True)
    monthly_price = models.DecimalField(max_digits=12, decimal_places=2)
    is_active = models.BooleanField(default=True)
    aliases = models.JSONField(default=list)


class RestaurantModule(TimeStampedModel):
    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, related_name="enabled_modules")
    module = models.ForeignKey(CatalogModule, on_delete=models.PROTECT, related_name="restaurant_links")
    enabled = models.BooleanField(default=True)
    enabled_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("restaurant", "module")


class ModuleDay(TimeStampedModel):
    """A module was on at some moment of this day, at the price of that day."""

    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, related_name="module_days")
    module = models.ForeignKey(CatalogModule, on_delete=models.PROTECT, related_name="+")
    date = models.DateField()
    monthly_price = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["restaurant", "module", "date"], name="uniq_module_day")]


class Wallet(TimeStampedModel):
    restaurant = models.OneToOneField("restaurants.Restaurant", on_delete=models.CASCADE, related_name="wallet")
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    next_debit_date = models.DateField(null=True, blank=True)
    # Days before this are never charged.
    billing_from = models.DateField(null=True, blank=True)


class WalletTransaction(TimeStampedModel):
    class Type(models.TextChoices):
        TOP_UP = "top_up", "Top-up"
        REFUND = "refund", "Refund"
        ADJUSTMENT = "adjustment", "Adjustment"
        COUPON = "coupon", "Coupon"
        USAGE_DEBIT = "usage_debit", "Usage debit"
        DUES_RECOVERY = "dues_recovery", "Dues recovery"

    class Status(models.TextChoices):
        SUCCESS = "success", "Success"
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"
        PENDING = "pending", "Pending"

    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="transactions")
    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, related_name="wallet_transactions")
    entry_type = models.CharField(max_length=24, choices=Type.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    balance_after = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SUCCESS)
    description = models.CharField(max_length=255, blank=True)
    method = models.CharField(max_length=80, blank=True)
    razorpay_payment_id = models.CharField(max_length=64, blank=True, unique=True, null=True)


class UsageTransaction(TimeStampedModel):
    class Status(models.TextChoices):
        PAID = "paid", "Paid"
        PARTIALLY_PAID = "partially_paid", "Partially paid"
        UNPAID = "unpaid", "Unpaid"

    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, related_name="usage_transactions")
    period = models.CharField(max_length=40)
    # Empty on bills from before daily charging.
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2)
    debited = models.DecimalField(max_digits=12, decimal_places=2)
    outstanding = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    balance_after = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PAID)
    wallet_transaction = models.ForeignKey(WalletTransaction, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["restaurant", "period_start"], name="uniq_usage_month")]


class UsageLine(TimeStampedModel):
    usage = models.ForeignKey(UsageTransaction, on_delete=models.CASCADE, related_name="lines")
    module = models.ForeignKey(CatalogModule, on_delete=models.PROTECT)
    label = models.CharField(max_length=120)
    days = models.PositiveSmallIntegerField(null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)


class RazorpayOrder(TimeStampedModel):
    restaurant = models.ForeignKey("restaurants.Restaurant", on_delete=models.CASCADE, related_name="razorpay_orders")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    razorpay_order_id = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=20, default="created")


class SetupRequest(TimeStampedModel):
    restaurant_name = models.CharField(max_length=160)
    owner_name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20)
    email = models.EmailField()
    city = models.CharField(max_length=80, blank=True)
    message = models.TextField(blank=True)
    module_codes = models.JSONField(default=list)
    monthly_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    restaurant_type = models.CharField(max_length=80, blank=True)
    kind = models.CharField(max_length=20, default="setup")  # setup | contact


class BillingCoupon(TimeStampedModel):
    class Kind(models.TextChoices):
        FIXED = "fixed", "Fixed amount"
        MONTHS_OF_ENABLED = "months_of_enabled", "Months of enabled modules"

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=120, blank=True)
    kind = models.CharField(max_length=32, choices=Kind.choices, default=Kind.MONTHS_OF_ENABLED)
    fixed_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    months = models.PositiveSmallIntegerField(default=1)
    max_redemptions = models.PositiveIntegerField(null=True, blank=True)
    per_restaurant_once = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    auto_apply_on_provision = models.BooleanField(default=False)

    def __str__(self):
        return self.code


class CouponRedemption(TimeStampedModel):
    coupon = models.ForeignKey(BillingCoupon, on_delete=models.CASCADE, related_name="redemptions")
    restaurant = models.ForeignKey(
        "restaurants.Restaurant", on_delete=models.CASCADE, related_name="coupon_redemptions"
    )
    redeemed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    amount_credited = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["coupon", "restaurant"], name="uniq_coupon_restaurant_redemption"),
        ]
