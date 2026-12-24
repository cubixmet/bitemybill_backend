from datetime import timedelta

from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel


class PrintHelper(RestaurantOwnedModel):
    """The small program on a shop computer that sends prints to the printers near it."""

    name = models.CharField(max_length=80)
    key_hash = models.CharField(max_length=64, unique=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    system = models.CharField(max_length=80, blank=True)
    # Printers installed on that computer, as it last told us.
    queues = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["name"]

    @property
    def online(self) -> bool:
        return bool(self.last_seen_at and self.last_seen_at > timezone.now() - timedelta(seconds=30))


class Printer(RestaurantOwnedModel):
    class Purpose(models.TextChoices):
        KITCHEN = "kitchen", "Kitchen tickets"
        BILL = "bill", "Bills"

    class Connection(models.TextChoices):
        WINDOW = "window", "Print window of the device in use"
        NETWORK = "network", "Network printer (LAN or Wi-Fi)"
        COMPUTER = "computer", "Printer installed on the helper's computer (USB or Bluetooth)"

    class Paper(models.TextChoices):
        MM58 = "58", "58 mm"
        MM80 = "80", "80 mm"
        A4 = "a4", "A4"

    name = models.CharField(max_length=80)
    purpose = models.CharField(max_length=10, choices=Purpose.choices)
    connection = models.CharField(max_length=10, choices=Connection.choices, default=Connection.WINDOW)
    paper = models.CharField(max_length=4, choices=Paper.choices, default=Paper.MM80)
    host = models.CharField(max_length=120, blank=True)
    port = models.PositiveIntegerField(default=9100)
    queue = models.CharField(max_length=160, blank=True)  # its name on the helper's computer
    helper = models.ForeignKey(PrintHelper, null=True, blank=True, on_delete=models.PROTECT, related_name="printers")
    # Kitchen only: what this printer prints. With all three empty it prints everything.
    # A dish named here goes before its category, and a category before a station.
    items = models.ManyToManyField("menu.MenuItem", blank=True, related_name="+")
    categories = models.ManyToManyField("menu.MenuCategory", blank=True, related_name="+")
    stations = models.JSONField(default=list, blank=True)
    copies = models.PositiveSmallIntegerField(default=1)
    large_text = models.BooleanField(default=False)
    cut = models.BooleanField(default=True)
    # Prints a kitchen ticket when it is sent, or a bill when it is paid.
    auto_print = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["purpose", "name"]

    @property
    def prints_everything(self) -> bool:
        return not (self.items.all() or self.categories.all() or self.stations)

    @property
    def needs_helper(self) -> bool:
        return self.connection != self.Connection.WINDOW


class PrintJob(RestaurantOwnedModel):
    """One print, with exactly what was printed."""

    class Kind(models.TextChoices):
        KOT = "kot", "Kitchen ticket"
        BILL = "bill", "Bill"
        PURCHASE = "purchase", "Purchase"
        TEST = "test", "Test"

    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting"
        PRINTING = "printing", "Printing"
        DONE = "done", "Printed"
        # A browser does not say whether the person pressed Print.
        SHOWN = "shown", "Print window opened"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Not needed"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.WAITING)
    printer = models.ForeignKey(Printer, null=True, blank=True, on_delete=models.SET_NULL, related_name="jobs")
    printer_name = models.CharField(max_length=80, blank=True)
    order = models.ForeignKey("orders.Order", null=True, blank=True, on_delete=models.CASCADE, related_name="print_jobs")
    ticket = models.ForeignKey(
        "orders.KitchenTicket", null=True, blank=True, on_delete=models.CASCADE, related_name="print_jobs"
    )
    purchase = models.ForeignKey(
        "inventory.PurchaseOrder", null=True, blank=True, on_delete=models.CASCADE, related_name="print_jobs"
    )
    title = models.CharField(max_length=160)
    document = models.JSONField(default=dict)
    # The same paper is made once. Printing it again is a new job that says so.
    key = models.CharField(max_length=200, null=True, blank=True)
    copy_number = models.PositiveSmallIntegerField(default=1)
    error = models.CharField(max_length=255, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    claimed_by = models.ForeignKey(PrintHelper, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    claimed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["restaurant", "-created_at"]),
            models.Index(
                fields=["restaurant", "created_at"], condition=Q(status__in=("waiting", "printing")), name="print_job_open"
            ),
        ]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "key"], condition=Q(key__isnull=False), name="print_job_once"),
        ]
