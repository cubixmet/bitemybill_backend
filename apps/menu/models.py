from django.db import models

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
    # Empty means the category's target, or else the shop's.
    target_food_cost_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ["name"]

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
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)

    class Meta:
        unique_together = ("combo", "item")
        ordering = ["created_at"]


class MenuModifierGroup(RestaurantOwnedModel):
    item = models.ForeignKey(MenuItem, on_delete=models.CASCADE, related_name="modifier_groups")
    name = models.CharField(max_length=80)
    required = models.BooleanField(default=False)
    min_select = models.PositiveSmallIntegerField(default=0)
    max_select = models.PositiveSmallIntegerField(default=1)


class MenuModifierOption(RestaurantOwnedModel):
    group = models.ForeignKey(MenuModifierGroup, on_delete=models.CASCADE, related_name="options")
    name = models.CharField(max_length=80)
    price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
