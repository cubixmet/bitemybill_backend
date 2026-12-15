from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel, TimeStampedModel


class StaffProfile(RestaurantOwnedModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="staff_profiles"
    )
    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    role_title = models.CharField(max_length=80, blank=True)
    wage_type = models.CharField(max_length=20, default="monthly")  # monthly, daily, hourly
    wage_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    joined_on = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    deleted_at = models.DateTimeField(null=True, blank=True)


class Attendance(RestaurantOwnedModel):
    class Mark(models.TextChoices):
        PRESENT = "present", "Present"
        ABSENT = "absent", "Absent"
        LEAVE = "leave", "Leave"
        HALF_DAY = "half_day", "Half Day"
        LATE = "late", "Late"

    staff = models.ForeignKey(StaffProfile, on_delete=models.CASCADE, related_name="attendance")
    date = models.DateField()
    mark = models.CharField(max_length=16, choices=Mark.choices, default=Mark.PRESENT)
    note = models.CharField(max_length=255, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    check_in_at = models.DateTimeField(null=True, blank=True)
    check_out_at = models.DateTimeField(null=True, blank=True)
    distance_m = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # A manager chose the mark, so clocking in and out leaves it alone.
    mark_fixed = models.BooleanField(default=False)

    class Meta:
        unique_together = ("staff", "date")

    @property
    def hours(self) -> Decimal | None:
        """Hours at work, without the breaks between two shifts. Empty while nothing is finished."""
        punches = list(self.punches.all())
        spans = [(p.in_at, p.out_at) for p in punches] or [(self.check_in_at, self.check_out_at)]
        seconds = sum((end - start).total_seconds() for start, end in spans if start and end and end > start)
        return (Decimal(seconds) / 3600).quantize(Decimal("0.01")) if seconds else None


class ClockPunch(RestaurantOwnedModel):
    """One clock-in and its clock-out, with where each was done. A day can have several."""

    attendance = models.ForeignKey(Attendance, on_delete=models.CASCADE, related_name="punches")
    in_at = models.DateTimeField()
    in_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    in_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    in_distance_m = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    out_at = models.DateTimeField(null=True, blank=True)
    out_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    out_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    out_distance_m = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Empty when the person did it. Otherwise who did it for them, and why times were changed.
    by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["in_at"]


class PaymentStatus(models.TextChoices):
    UNPAID = "unpaid", "Unpaid"
    PARTIAL = "partial", "Partial"
    PAID = "paid", "Paid"


class DailyWageSettlement(RestaurantOwnedModel):
    staff = models.ForeignKey(StaffProfile, on_delete=models.CASCADE, related_name="daily_wages")
    date = models.DateField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    approved = models.BooleanField(default=False)
    approved_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(max_length=16, default="manual")  # auto | manual
    days = models.DecimalField(max_digits=5, decimal_places=2, default=1)
    hours = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    payment_status = models.CharField(
        max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    @property
    def pending_amount(self) -> Decimal:
        pending = self.amount - self.amount_paid
        return pending if pending > 0 else Decimal("0")


class PayrollRun(RestaurantOwnedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        PARTIAL = "partial", "Partially paid"
        PAID = "paid", "Paid"

    period = models.CharField(max_length=32)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    approved_at = models.DateTimeField(null=True, blank=True)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    source = models.CharField(max_length=16, default="auto")  # auto | manual
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        unique_together = ("restaurant", "period")

    @property
    def pending_amount(self) -> Decimal:
        pending = self.total - self.amount_paid
        return pending if pending > 0 else Decimal("0")


class Payslip(TimeStampedModel):
    run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name="slips")
    staff = models.ForeignKey(StaffProfile, on_delete=models.CASCADE)
    gross = models.DecimalField(max_digits=12, decimal_places=2)
    deductions = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    net = models.DecimalField(max_digits=12, decimal_places=2)
    allowance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    overtime = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    bonus = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    advance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # The deduction above was taken from advances on record (StaffAdvance).
    advance_tracked = models.BooleanField(default=False)
    wage_basis = models.CharField(max_length=20, default="monthly")
    days_worked = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    hours_worked = models.DecimalField(max_digits=7, decimal_places=2, default=0)
    source = models.CharField(max_length=16, default="auto")
    payment_status = models.CharField(
        max_length=16, choices=PaymentStatus.choices, default=PaymentStatus.UNPAID
    )
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    @property
    def pending_amount(self) -> Decimal:
        pending = self.net - self.amount_paid
        return pending if pending > 0 else Decimal("0")


class PayrollPayment(TimeStampedModel):
    """Partial or full settlement against a payslip or daily wage."""

    restaurant = models.ForeignKey(
        "restaurants.Restaurant", on_delete=models.CASCADE, related_name="payroll_payments"
    )
    payslip = models.ForeignKey(Payslip, null=True, blank=True, on_delete=models.CASCADE, related_name="payments")
    daily_wage = models.ForeignKey(
        DailyWageSettlement, null=True, blank=True, on_delete=models.CASCADE, related_name="payments"
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=40, blank=True, default="Cash")
    account = models.ForeignKey("accounting.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    note = models.CharField(max_length=255, blank=True)
    # Settled with money the person already had, so nothing leaves an account.
    from_advance = models.BooleanField(default=False)
    paid_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Sent by the form, so a double click is recorded once.
    request_id = models.UUIDField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "request_id"],
                condition=models.Q(request_id__isnull=False),
                name="payroll_payment_once_per_request",
            )
        ]


class StaffAdvance(RestaurantOwnedModel):
    """Money given before it was earned, or given back by the person."""

    class Kind(models.TextChoices):
        GIVEN = "given", "Given"
        RETURNED = "returned", "Returned in cash"

    staff = models.ForeignKey(StaffProfile, on_delete=models.PROTECT, related_name="advances")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.GIVEN)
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
                name="staff_advance_request_once",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="staff_advance_positive"),
        ]
