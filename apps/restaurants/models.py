import hashlib
import secrets

from decimal import Decimal

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel, TimeStampedModel
from apps.restaurants.constants import PERMISSION_ACTIONS, PERMISSION_SCOPES
from apps.restaurants.storefront_hosts import storefront_host, storefront_subdomain, storefront_url


class Restaurant(TimeStampedModel):
    class AccountStatus(models.TextChoices):
        ACTIVE = "active", "Active"
        PAYMENT_DUE = "payment_due", "Payment Due"
        SCHEDULED_FOR_DELETION = "scheduled_for_deletion", "Scheduled for deletion"

    class CustomDomainStatus(models.TextChoices):
        NONE = "none", "None"
        PENDING = "pending", "Pending DNS"
        ACTIVE = "active", "Active"

    name = models.CharField(max_length=160)
    slug = models.SlugField(unique=True, max_length=80)
    owner_name = models.CharField(max_length=120, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    restaurant_type = models.CharField(max_length=80, blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=80, blank=True)
    branch = models.CharField(max_length=80, default="Main")
    location = models.CharField(max_length=160, blank=True)
    initials = models.CharField(max_length=4, blank=True)
    currency = models.CharField(max_length=8, default="INR")
    timezone = models.CharField(max_length=64, default="Asia/Kolkata")
    order_prefix = models.CharField(max_length=8, default="MK")
    theme = models.CharField(max_length=40, default="fresh-green")
    description = models.TextField(blank=True)
    # Custom branded site (manually designed) — requires `custom_storefront` module.
    custom_domain = models.CharField(max_length=255, blank=True, db_index=True)
    custom_domain_status = models.CharField(
        max_length=20, choices=CustomDomainStatus.choices, default=CustomDomainStatus.NONE
    )
    account_status = models.CharField(
        max_length=32, choices=AccountStatus.choices, default=AccountStatus.ACTIVE
    )
    grace_months_used = models.PositiveSmallIntegerField(default=0)
    outstanding_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def is_operational(self):
        return self.account_status != self.AccountStatus.SCHEDULED_FOR_DELETION and not self.is_archived

    @property
    def pwa_subdomain(self) -> str:
        return storefront_subdomain(self.slug)

    @property
    def pwa_host(self) -> str:
        return storefront_host(self.slug)

    @property
    def pwa_url(self) -> str:
        return storefront_url(self.slug)


class RestaurantSettings(TimeStampedModel):
    restaurant = models.OneToOneField(Restaurant, on_delete=models.CASCADE, related_name="settings")
    tax_enabled = models.BooleanField(default=True)
    tax_name = models.CharField(max_length=20, default="GST")
    gstin = models.CharField(max_length=15, blank=True, default="")
    # Restaurants on the 5% rate may not claim the GST they pay, so this starts off.
    claim_input_tax = models.BooleanField(default=False)
    # Empty until the owner starts the books. New shops start on their first day.
    books_started_at = models.DateTimeField(null=True, blank=True, default=timezone.now)
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=5)
    tax_inclusive = models.BooleanField(default=False)
    order_types = models.JSONField(default=list)
    payment_methods = models.JSONField(default=list)
    opening_time = models.CharField(max_length=8, default="11:00")
    closing_time = models.CharField(max_length=8, default="23:30")
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=40)
    packaging_fee = models.DecimalField(max_digits=10, decimal_places=2, default=15)
    min_order = models.DecimalField(max_digits=10, decimal_places=2, default=300)
    delivery_radius_km = models.DecimalField(max_digits=6, decimal_places=2, default=6)
    invoice_footer = models.TextField(blank=True)
    # A line at the very top of the bill, such as an offer. The picture is a BillBanner.
    bill_banner_text = models.CharField(max_length=160, blank=True, default="")
    # Off: a sale goes through, stock shows the shortage and staff are told.
    block_sale_when_short = models.BooleanField(default=False)
    # Food cost limits. A dish or its category may have a target of its own.
    target_food_cost_pct = models.DecimalField(max_digits=5, decimal_places=2, default=35)
    min_margin_pct = models.DecimalField(max_digits=5, decimal_places=2, default=50)
    cost_rise_alert_pct = models.DecimalField(max_digits=5, decimal_places=2, default=10)
    # A weekly alert when this much of the food leaving stock was wasted. 0 turns it off.
    waste_alert_pct = models.DecimalField(max_digits=5, decimal_places=2, default=5)
    # Location-based login / on-site check-in
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    login_radius_m = models.PositiveIntegerField(default=200)
    require_location_login = models.BooleanField(default=False)
    # Clocking in and out only works within the same radius.
    clock_needs_location = models.BooleanField(default=False)
    # Someone who worked fewer hours than this is paid for half a day. 0 turns it off.
    half_day_under_hours = models.DecimalField(max_digits=4, decimal_places=2, default=0)
    # Monthly staff are paid for the days they clocked in, out of this many working days.
    pay_by_clock = models.BooleanField(default=False)
    month_working_days = models.PositiveSmallIntegerField(default=26)

    def save(self, *args, **kwargs):
        if not self.order_types:
            self.order_types = ["Dine-in", "Takeaway", "Delivery"]
        if not self.payment_methods:
            self.payment_methods = ["Cash", "UPI", "Card"]
        is_new = self._state.adding
        with transaction.atomic():
            super().save(*args, **kwargs)
            TaxSlab.ensure(self.restaurant_id, self.tax_rate, *([TaxSlab.USUAL_RATE] if is_new else []))


class BillBanner(TimeStampedModel):
    """The picture at the top of printed bills, ready for the printer. Apart, because settings load often."""

    restaurant = models.OneToOneField(Restaurant, on_delete=models.CASCADE, related_name="bill_banner")
    image = models.TextField()  # a data: address of a small grey PNG
    width = models.PositiveSmallIntegerField()
    height = models.PositiveSmallIntegerField()


class WifiPortal(TimeStampedModel):
    """The page a guest sees after joining the restaurant's Wi-Fi."""

    restaurant = models.OneToOneField(Restaurant, on_delete=models.CASCADE, related_name="wifi_portal")
    is_enabled = models.BooleanField(default=False)
    headline = models.CharField(max_length=80, blank=True, default="")
    message = models.CharField(max_length=300, blank=True, default="")
    offer_title = models.CharField(max_length=80, blank=True, default="")
    offer_text = models.CharField(max_length=200, blank=True, default="")
    color = models.CharField(max_length=7, blank=True, default="")  # like #1f5138
    show_combos = models.BooleanField(default=True)
    ask_contact = models.BooleanField(default=False)
    cover = models.BinaryField(null=True, blank=True)  # a JPEG
    router = models.CharField(max_length=20, default="none")  # a code from wifi_routers.ROUTERS
    router_address = models.CharField(max_length=120, blank=True, default="")  # its hotspot page, inside the restaurant


class WifiPortalDay(RestaurantOwnedModel):
    """How often the page was used on one day. Only numbers, nothing about a guest or a device."""

    day = models.DateField()
    opened = models.PositiveIntegerField(default=0)
    connected = models.PositiveIntegerField(default=0)
    menu = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = ("restaurant", "day")
        ordering = ["day"]


class WifiGuest(RestaurantOwnedModel):
    """Asked for offers on the Wi-Fi page. Anybody can type any number there, so it never touches a customer's record."""

    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=20)
    agreed_to = models.CharField(max_length=300)  # the words the guest said yes to
    agreed_at = models.DateTimeField()

    class Meta:
        unique_together = ("restaurant", "phone")
        ordering = ["-agreed_at"]


class TaxSlab(RestaurantOwnedModel):
    """One GST rate a restaurant charges.

    The default slab is the one whose rate is `RestaurantSettings.tax_rate`. A dish with a rate of
    its own (`MenuItem.tax_rate`) uses the slab with that rate. Rates are unique in a restaurant, so
    neither needs a second link that could disagree.
    """

    USUAL_RATE = Decimal("5")

    name = models.CharField(max_length=40)
    rate = models.DecimalField(max_digits=5, decimal_places=2)

    class Meta:
        ordering = ["rate"]
        constraints = [
            models.UniqueConstraint(fields=["restaurant", "rate"], name="tax_slab_rate_once"),
            models.CheckConstraint(condition=models.Q(rate__gte=0, rate__lte=100), name="tax_slab_rate_range"),
        ]

    def __str__(self):
        return self.name

    @staticmethod
    def usual_name(rate) -> str:
        return f"GST {Decimal(str(rate)).normalize():f}%"

    @classmethod
    def ensure(cls, restaurant_id, *rates):
        """Make a slab for each rate that has none."""
        for rate in {Decimal(str(rate)).quantize(Decimal("0.01")) for rate in rates}:
            cls.objects.get_or_create(restaurant_id=restaurant_id, rate=rate, defaults={"name": cls.usual_name(rate)})


class RestaurantTheme(TimeStampedModel):
    restaurant = models.OneToOneField(Restaurant, on_delete=models.CASCADE, related_name="theme_record")
    theme_id = models.CharField(max_length=40, default="fresh-green")
    logo_name = models.CharField(max_length=160, blank=True)
    cover_name = models.CharField(max_length=160, blank=True)


class Permission(TimeStampedModel):
    scope = models.CharField(max_length=40, choices=[(s, s) for s in PERMISSION_SCOPES])
    action = models.CharField(max_length=20, choices=[(a, a) for a in PERMISSION_ACTIONS])

    class Meta:
        unique_together = ("scope", "action")

    def __str__(self):
        return f"{self.scope}:{self.action}"


class Role(TimeStampedModel):
    """What someone may do.

    Owner is fixed: one role for everybody, with full access. The other roles belong to a restaurant,
    which changes them as it likes. Those without a restaurant are the starting set it gets a copy of.
    """

    OWNER = "owner"

    restaurant = models.ForeignKey(Restaurant, null=True, blank=True, on_delete=models.CASCADE, related_name="roles")
    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=80)
    description = models.CharField(max_length=255, blank=True)
    is_system = models.BooleanField(default=True)
    permissions = models.ManyToManyField(Permission, blank=True, related_name="roles")

    def __str__(self):
        return self.name

    @property
    def is_owner(self) -> bool:
        return self.code == self.OWNER

    def grants(self) -> set[tuple[str, str]]:
        if self.is_owner:
            return {(scope, action) for scope in PERMISSION_SCOPES for action in PERMISSION_ACTIONS}
        return {(p.scope, p.action) for p in self.permissions.all()}

    @classmethod
    def starting_code(cls, code, restaurant_id) -> str:
        return f"{code}-{restaurant_id.hex[:12]}"

    @classmethod
    def available_to(cls, restaurant):
        return cls.objects.filter(models.Q(restaurant=restaurant) | models.Q(restaurant=None, code=cls.OWNER))

    @classmethod
    @transaction.atomic
    def give_starting_set(cls, restaurant):
        """Copy the starting roles to a restaurant that has none, and move its people over to them."""
        if cls.objects.filter(restaurant=restaurant).exists():
            return 0
        starting = cls.objects.filter(restaurant=None, is_system=True).exclude(code=cls.OWNER)
        for role in starting.prefetch_related("permissions"):
            own = cls.objects.create(
                restaurant=restaurant,
                code=cls.starting_code(role.code, restaurant.pk),
                name=role.name,
                description=role.description,
                is_system=False,
            )
            own.permissions.set(role.permissions.all())
            RestaurantMembership.objects.filter(restaurant=restaurant, role=role).update(role=own)
        return len(starting)


class RestaurantMembership(TimeStampedModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships")
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="memberships")
    role = models.ForeignKey(Role, on_delete=models.RESTRICT, related_name="memberships")
    is_active = models.BooleanField(default=True)
    pos_pin = models.CharField(max_length=128, blank=True)

    class Meta:
        unique_together = ("user", "restaurant")

    def has_permission(self, scope: str, action: str = "View") -> bool:
        if self.role.is_owner:
            return True
        return self.role.permissions.filter(scope=scope, action=action).exists()


class StorefrontAPIToken(TimeStampedModel):
    """Long-lived token for custom restaurant websites to call the partner data API."""

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name="storefront_api_tokens")
    name = models.CharField(max_length=120, default="Custom website")
    prefix = models.CharField(max_length=16, db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    scopes = models.JSONField(default=list)  # e.g. ["menu", "orders", "loyalty", "customers"]
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="created_storefront_tokens"
    )

    class Meta:
        ordering = ["-created_at"]

    @staticmethod
    def hash_token(raw: str) -> str:
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def issue(cls, *, restaurant, name: str, scopes=None, created_by=None):
        raw = f"bmb_sf_{secrets.token_urlsafe(32)}"
        obj = cls.objects.create(
            restaurant=restaurant,
            name=name or "Custom website",
            prefix=raw[:16],
            token_hash=cls.hash_token(raw),
            scopes=scopes or ["menu", "orders", "loyalty", "restaurant"],
            created_by=created_by,
        )
        return obj, raw

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None
