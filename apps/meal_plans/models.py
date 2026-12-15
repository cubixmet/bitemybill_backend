from decimal import Decimal

from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel, TimeStampedModel
from apps.orders.models import Order


class MealPlan(RestaurantOwnedModel):
    """Something a regular customer can pay for ahead, such as "Monthly lunch, 26 meals"."""

    class Period(models.TextChoices):
        DAILY = "daily", "One day"
        WEEKLY = "weekly", "One week"
        MONTHLY = "monthly", "One month"
        CUSTOM = "custom", "Number of days"

    class Basis(models.TextChoices):
        MEALS = "meals", "A number of meals"
        RUPEES = "rupees", "A rupee balance"

    name = models.CharField(max_length=120)
    description = models.CharField(max_length=255, blank=True)
    period = models.CharField(max_length=10, choices=Period.choices, default=Period.MONTHLY)
    days = models.PositiveSmallIntegerField(null=True, blank=True)  # only for a custom period
    basis = models.CharField(max_length=10, choices=Basis.choices, default=Basis.MEALS)
    price = models.DecimalField(max_digits=12, decimal_places=2)  # GST included
    meals = models.PositiveSmallIntegerField(null=True, blank=True)
    meals_per_day = models.PositiveSmallIntegerField(default=1)
    order_type = models.CharField(max_length=20, choices=Order.Type.choices, default=Order.Type.TAKEAWAY)
    is_active = models.BooleanField(default=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(condition=Q(price__gt=0), name="meal_plan_price_positive"),
            models.CheckConstraint(condition=~Q(basis="meals") | Q(meals__gt=0), name="meal_plan_has_meals"),
            models.CheckConstraint(condition=~Q(period="custom") | Q(days__gt=0), name="meal_plan_has_days"),
        ]


class MealPlanDish(TimeStampedModel):
    """What one meal of the plan normally contains."""

    plan = models.ForeignKey(MealPlan, on_delete=models.CASCADE, related_name="dishes")
    menu_item = models.ForeignKey("menu.MenuItem", on_delete=models.CASCADE, related_name="+")
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)

    class Meta:
        ordering = ["created_at"]
        unique_together = ("plan", "menu_item")


class MealSubscription(RestaurantOwnedModel):
    """One customer's plan. The terms are copied, so changing the plan later leaves it alone."""

    customer = models.ForeignKey("customers.RestaurantCustomer", on_delete=models.PROTECT, related_name="meal_subscriptions")
    plan = models.ForeignKey(MealPlan, on_delete=models.PROTECT, related_name="subscriptions")
    renewed_from = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="renewed_as"
    )
    plan_name = models.CharField(max_length=120)
    basis = models.CharField(max_length=10, choices=MealPlan.Basis.choices)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    meals = models.PositiveSmallIntegerField(null=True, blank=True)
    meals_per_day = models.PositiveSmallIntegerField(default=1)
    order_type = models.CharField(max_length=20, choices=Order.Type.choices)
    delivery_address = models.TextField(blank=True)
    note = models.CharField(max_length=255, blank=True)  # printed on the kitchen ticket
    start_on = models.DateField()
    end_on = models.DateField()
    # Worked out from the payments and the meals. Never typed.
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)  # less refunds
    amount_used = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    meals_used = models.PositiveSmallIntegerField(default=0)
    # Unused money the shop kept when it was closed.
    amount_kept = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_reason = models.CharField(max_length=255, blank=True)
    request_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ["-start_on", "-created_at"]
        indexes = [models.Index(fields=["restaurant", "end_on"])]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=Q(request_id__isnull=False),
                name="meal_subscription_request_once",
            ),
            models.CheckConstraint(condition=Q(price__gt=0), name="meal_subscription_price_positive"),
        ]

    @property
    def balance(self) -> Decimal:
        """Money received and not used yet."""
        return self.amount_paid - self.amount_used - self.amount_kept

    @property
    def to_collect(self) -> Decimal:
        return Decimal("0") if self.closed_at else max(self.price - self.amount_paid, Decimal("0"))

    @property
    def meals_left(self):
        return None if self.meals is None else max(self.meals - self.meals_used, 0)

    @property
    def pause_now(self):
        today = timezone.localdate()
        return next(
            (p for p in self.pauses.all() if p.start_on <= today and (p.end_on is None or today <= p.end_on)), None
        )

    @property
    def status(self) -> str:
        today = timezone.localdate()
        if self.closed_at:
            return "closed"
        if self.meals_left == 0 or (self.meals is None and self.amount_used >= self.price):
            return "used_up"
        if self.end_on < today:
            return "expired"
        if self.pause_now:
            return "paused"
        return "upcoming" if self.start_on > today else "active"


class MealPause(RestaurantOwnedModel):
    """Days the customer is away. The same number of days is added to the end date."""

    subscription = models.ForeignKey(MealSubscription, on_delete=models.CASCADE, related_name="pauses")
    start_on = models.DateField()
    end_on = models.DateField(null=True, blank=True)  # last day away; empty until they are back
    days_added = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["start_on"]


class MealPayment(RestaurantOwnedModel):
    """Money received ahead for a subscription, or given back."""

    class Kind(models.TextChoices):
        PAYMENT = "payment", "Payment"
        REFUND = "refund", "Refund"

    subscription = models.ForeignKey(MealSubscription, on_delete=models.PROTECT, related_name="payments")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PAYMENT)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=40, default="Cash")
    account = models.ForeignKey("accounting.Account", null=True, on_delete=models.PROTECT, related_name="+")
    paid_on = models.DateField(default=timezone.localdate)
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=255, blank=True)
    request_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ["paid_on", "created_at"]
        indexes = [models.Index(fields=["restaurant", "paid_on"])]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=Q(request_id__isnull=False),
                name="meal_payment_request_once",
            ),
            models.CheckConstraint(condition=Q(amount__gt=0), name="meal_payment_positive"),
        ]
