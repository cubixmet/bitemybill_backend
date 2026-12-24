from decimal import ROUND_HALF_UP, Decimal

from django.db import models
from django.utils import timezone

from apps.common.models import RestaurantOwnedModel, SoftDeleteModel, TimeStampedModel


class MenuCategory(RestaurantOwnedModel, SoftDeleteModel):
    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80)
    emoji = models.CharField(max_length=8, blank=True, default="")
    description = models.CharField(max_length=160, blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # Empty means the shop's own target.
    target_food_cost_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)

    class Meta:
        unique_together = ("restaurant", "slug")
        ordering = ["sort_order", "name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify

            self.slug = slugify(self.name)[:80] or "item"
        super().save(*args, **kwargs)


class MenuItem(RestaurantOwnedModel, SoftDeleteModel):
    class ComboOffer(models.TextChoices):
        PRICE = "price", "Own price"
        AMOUNT = "amount", "Rupees off"
        PERCENT = "percent", "Percent off"

    # Primary category (kept for sorting/compat); also linked via M2M `categories`.
    category = models.ForeignKey(
        MenuCategory,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="primary_items",
    )
    categories = models.ManyToManyField(
        MenuCategory,
        related_name="menu_items",
        blank=True,
    )
    name = models.CharField(max_length=160)
    # Typed at the till to find the dish quickly. Always in capitals; empty means none.
    short_code = models.CharField(max_length=12, blank=True, default="")
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Empty means the shop's own rate. 0 means no tax on this dish.
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    hsn_code = models.CharField(max_length=10, blank=True, default="")
    is_available = models.BooleanField(default=True)
    is_veg = models.BooleanField(default=False)
    prep_minutes = models.PositiveIntegerField(default=15)
    station = models.CharField(max_length=40, blank=True)
    image_url = models.URLField(blank=True)
    tags = models.JSONField(default=list)
    points = models.PositiveIntegerField(default=0)
    # Where a sale takes its stock from: a recipe, a stock item sold as it is, or a combo's parts.
    # With none of these the dish sells normally and stock does not move.
    recipe = models.ForeignKey(
        "production.Recipe", null=True, blank=True, on_delete=models.SET_NULL, related_name="menu_items"
    )
    # How much of the recipe's yield one dish uses, e.g. 2 of the 40 porottas.
    recipe_portion = models.DecimalField(max_digits=12, decimal_places=4, default=1)
    stock_item = models.ForeignKey(
        "inventory.InventoryItem", null=True, blank=True, on_delete=models.SET_NULL, related_name="menu_items"
    )
    stock_qty = models.DecimalField(max_digits=12, decimal_places=4, default=1)
    stock_unit = models.CharField(max_length=16, blank=True, default="")
    is_combo = models.BooleanField(default=False)
    # How a combo is priced. An offer follows the dishes inside: when their prices change, so does the combo's.
    combo_offer = models.CharField(max_length=8, choices=ComboOffer.choices, default=ComboOffer.PRICE)
    combo_off = models.DecimalField(max_digits=12, decimal_places=2, default=0)  # rupees or percent off
    # The days a combo is sold. Empty means no limit on that side.
    offer_from = models.DateField(null=True, blank=True)
    offer_until = models.DateField(null=True, blank=True)
    # Empty means the category's target, or else the shop's.
    target_food_cost_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    # What staff should offer with this dish.
    suggestions = models.ManyToManyField("self", symmetrical=False, related_name="suggested_with", blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["restaurant", "short_code"],
                condition=models.Q(deleted_at__isnull=True) & ~models.Q(short_code=""),
                name="menu_item_short_code_once",
            )
        ]

    @property
    def separate_price(self):
        """What a combo's dishes cost when bought one by one."""
        return sum((part.item.price * part.quantity for part in self.components.all()), Decimal("0")).quantize(
            Decimal("0.01")
        )

    def offer_price(self):
        """The price of a combo from its offer."""
        if self.combo_offer == self.ComboOffer.PRICE:
            return self.price
        full = self.separate_price
        off = self.combo_off if self.combo_offer == self.ComboOffer.AMOUNT else full * self.combo_off / 100
        return max(full - off, Decimal("0")).quantize(Decimal("0.01"), ROUND_HALF_UP)

    def not_sold_because(self) -> str:
        """Why this dish cannot be ordered now, or nothing."""
        if not self.is_available:
            return "Sold out"
        if not self.is_combo:
            return ""
        today = timezone.localdate()
        if self.offer_from and today < self.offer_from:
            return f"Starts on {self.offer_from:%d %b}"
        if self.offer_until and today > self.offer_until:
            return f"Ended on {self.offer_until:%d %b}"
        off = [part.item.name for part in self.components.all() if part.item.deleted_at or not part.item.is_available]
        return f"{', '.join(off)} {'is' if len(off) == 1 else 'are'} sold out" if off else ""

    def sync_primary_category(self):
        """Keep FK primary in sync with the first M2M category."""
        first = self.categories.order_by("sort_order", "name").first()
        if first and self.category_id != first.id:
            self.category = first
            self.save(update_fields=["category", "updated_at"])
        elif not first and self.category_id:
            self.category = None
            self.save(update_fields=["category", "updated_at"])


class DishCostRecord(RestaurantOwnedModel):
    """What a dish cost from this day on. One row for each day its cost or price changed."""

    menu_item = models.ForeignKey(MenuItem, on_delete=models.CASCADE, related_name="cost_records")
    recorded_on = models.DateField()
    cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # empty: not known
    price = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        ordering = ["recorded_on"]
        unique_together = ("menu_item", "recorded_on")


class ComboComponent(TimeStampedModel):
    combo = models.ForeignKey(MenuItem, on_delete=models.CASCADE, related_name="components")
    item = models.ForeignKey(MenuItem, on_delete=models.PROTECT, related_name="in_combos")
    quantity = models.DecimalField(max_digits=10, decimal_places=3, default=1)

    class Meta:
        unique_together = ("combo", "item")
        ordering = ["created_at"]


class MenuModifierGroup(RestaurantOwnedModel):
    """The sizes of a dish, or a set of extras for it."""

    class Kind(models.TextChoices):
        # One is chosen, and its price is the price of the dish.
        VARIANT = "variant", "Sizes"
        # Each one chosen adds its price.
        ADDON = "addon", "Add-ons"

    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.ADDON)
    sort_order = models.PositiveSmallIntegerField(default=0)
    item = models.ForeignKey(MenuItem, on_delete=models.CASCADE, related_name="modifier_groups")
    name = models.CharField(max_length=80)
    required = models.BooleanField(default=False)
    min_select = models.PositiveSmallIntegerField(default=0)
    max_select = models.PositiveSmallIntegerField(default=1)  # 0 means no limit

    class Meta:
        ordering = ["sort_order", "created_at"]


class MenuModifierOption(RestaurantOwnedModel):
    group = models.ForeignKey(MenuModifierGroup, on_delete=models.CASCADE, related_name="options")
    name = models.CharField(max_length=80)
    price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Sizes only: how much of the dish's recipe or stock this size uses. Half a biriyani is 0.5.
    portion = models.DecimalField(max_digits=8, decimal_places=3, default=1)
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "created_at"]
