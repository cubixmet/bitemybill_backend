import re
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Prefetch, Q
from rest_framework import serializers

from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.inventory.units import UnitBook
from apps.menu.costing import dish_cost, with_stock_links
from apps.menu.models import ComboComponent, MenuCategory, MenuItem, MenuModifierGroup, MenuModifierOption
from apps.restaurants.models import TaxSlab


COMBO_FIELDS = ("is_combo", "combo_offer", "combo_off", "offer_from", "offer_until", "components")


def reprice_combos(dish):
    """A dish changed its price, so combos sold at an offer on their dishes change too."""
    for combo in MenuItem.objects.filter(components__item=dish, deleted_at__isnull=True).exclude(
        combo_offer=MenuItem.ComboOffer.PRICE
    ):
        price = combo.offer_price()
        if price != combo.price:
            combo.price = price
            combo.save(update_fields=["price", "updated_at"])


def combo_figures(item) -> dict:
    """What the dishes cost one by one, and what the combo saves."""
    if not item.is_combo:
        return {"separate_price": None, "saving": None}
    separate = item.separate_price
    return {"separate_price": separate, "saving": max(separate - item.price, Decimal("0"))}


class ModifierOptionSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False)

    class Meta:
        model = MenuModifierOption
        fields = ("id", "name", "price", "portion")
        extra_kwargs = {"price": {"min_value": Decimal("0")}, "portion": {"min_value": Decimal("0.001")}}


class ModifierGroupSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(required=False)
    options = ModifierOptionSerializer(many=True)

    class Meta:
        model = MenuModifierGroup
        fields = ("id", "kind", "name", "required", "min_select", "max_select", "options")

    def validate(self, attrs):
        names = [option["name"].strip().lower() for option in attrs["options"]]
        if not names:
            raise serializers.ValidationError({"options": f"Add at least one choice to {attrs['name']}"})
        if len(set(names)) != len(names):
            raise serializers.ValidationError({"options": f"Two choices in {attrs['name']} have the same name"})
        most = attrs.get("max_select", 0)
        if attrs.get("kind") == MenuModifierGroup.Kind.VARIANT:
            attrs["max_select"] = 1
        elif most and attrs.get("min_select", 0) > most:
            raise serializers.ValidationError({"min_select": "The least to choose is more than the most"})
        return attrs


def save_modifier_groups(item, groups):
    """`groups` is every size and add-on of the dish. What is left out goes. Past bills keep their own copy."""

    def save(model, rows, owner, **fixed):
        kept = {row.pk: row for row in owner}
        for order, row in enumerate(rows):
            values = {**{name: value for name, value in row.items() if name not in ("id", "options")}, "sort_order": order}
            record = kept.pop(row.get("id"), None) or model(restaurant_id=item.restaurant_id, **fixed)
            for name, value in values.items():
                setattr(record, name, value)
            record.save()
            yield record, row
        model.objects.filter(pk__in=list(kept)).delete()

    for group, row in save(MenuModifierGroup, groups, item.modifier_groups.all(), item=item):
        list(save(MenuModifierOption, row["options"], group.options.all(), group=group))
    getattr(item, "_prefetched_objects_cache", {}).pop("modifier_groups", None)


class MenuCategoryBriefSerializer(serializers.ModelSerializer):
    class Meta:
        model = MenuCategory
        fields = ("id", "name", "slug", "emoji", "description", "sort_order", "is_active")


class ComboComponentSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="item.name", read_only=True)
    price = serializers.DecimalField(source="item.price", max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = ComboComponent
        fields = ("item", "name", "price", "quantity")
        extra_kwargs = {"quantity": {"min_value": Decimal("0.001")}}


class MenuItemSerializer(serializers.ModelSerializer):
    modifier_groups = ModifierGroupSerializer(many=True, required=False)
    suggestions = serializers.PrimaryKeyRelatedField(
        many=True, required=False, queryset=MenuItem.objects.filter(deleted_at__isnull=True)
    )
    category_name = serializers.CharField(source="category.name", read_only=True, allow_null=True)
    categories = MenuCategoryBriefSerializer(many=True, read_only=True)
    category_ids = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=MenuCategory.objects.all(),
        source="categories",
        required=False,
        write_only=True,
    )
    components = ComboComponentSerializer(many=True, required=False)
    recipe_name = serializers.CharField(source="recipe.name", read_only=True, default="")
    stock_item_name = serializers.CharField(source="stock_item.name", read_only=True, default="")

    class Meta:
        model = MenuItem
        fields = (
            "id",
            "category",
            "category_name",
            "categories",
            "category_ids",
            "name",
            "short_code",
            "suggestions",
            "description",
            "price",
            "cost",
            "tax_rate",
            "hsn_code",
            "is_available",
            "is_veg",
            "prep_minutes",
            "station",
            "image_url",
            "tags",
            "points",
            "modifier_groups",
            "recipe",
            "recipe_name",
            "recipe_portion",
            "stock_item",
            "stock_item_name",
            "stock_qty",
            "stock_unit",
            *COMBO_FIELDS,
        )
        extra_kwargs = {
            # A combo with an offer gets its price from its dishes.
            "price": {"min_value": Decimal("0"), "required": False},
            "combo_off": {"min_value": Decimal("0")},
            "tax_rate": {"min_value": Decimal("0"), "max_value": Decimal("100")},
            "cost": {"min_value": Decimal("0")},
            "recipe_portion": {"min_value": Decimal("0.0001")},
            "stock_qty": {"min_value": Decimal("0.0001")},
        }

    def to_representation(self, obj):
        """Adds the worked-out food cost. `cost` stays what the staff typed in."""
        data = super().to_representation(obj)
        cost = dish_cost(obj, self.context.setdefault("units", UnitBook()))
        data.update(food_cost=cost.amount, cost_source=cost.source, can_make=cost.can_make)
        data.update(combo_figures(obj), not_sold_because=obj.not_sold_because())
        return data

    def validate(self, attrs):
        def value(name, default=None):
            return attrs[name] if name in attrs else getattr(self.instance, name, default)

        is_combo, recipe, stock_item = value("is_combo", False), value("recipe"), value("stock_item")
        if sum(map(bool, (is_combo, recipe, stock_item))) > 1:
            raise serializers.ValidationError(
                {"detail": "Choose one: a recipe, a stock item, or a combo. Using two would take stock twice"}
            )
        if stock_item:
            try:
                UnitBook().factor(value("stock_unit", ""), stock_item)
            except ValueError as exc:
                raise serializers.ValidationError({"stock_unit": str(exc)}) from exc
        self._check_choices(attrs)
        parts = attrs.get("components")
        if is_combo:
            if self.instance and self.instance.in_combos.exists():
                raise serializers.ValidationError({"is_combo": "This dish is part of another combo"})
            if not parts and (parts is not None or not self.instance or not self.instance.components.exists()):
                raise serializers.ValidationError({"components": "Add at least one dish to the combo"})
        if parts:
            items = [part.get("item") for part in parts]
            if None in items:
                raise serializers.ValidationError({"components": "Choose a dish on every line"})
            if any(item.is_combo or item.deleted_at or item == self.instance for item in items):
                raise serializers.ValidationError({"components": "A combo can only contain single dishes on the menu"})
            if len(set(items)) != len(items):
                raise serializers.ValidationError({"components": "Each dish can be listed once. Change its quantity"})
        if is_combo:
            self._check_offer(value, parts)
        elif self.instance is None and attrs.get("price") is None:
            raise serializers.ValidationError({"price": "Enter the price"})
        return attrs

    def _check_choices(self, attrs):
        """A dish sold only by size has the price of its smallest size on the menu."""
        groups = attrs.get("modifier_groups")
        sizes = [group for group in groups or [] if group.get("kind") == MenuModifierGroup.Kind.VARIANT]
        if len(sizes) > 1:
            raise serializers.ValidationError({"modifier_groups": "Put all the sizes in one list"})
        if groups is None and "price" in attrs and self.instance:
            sizes = self.instance.modifier_groups.filter(kind=MenuModifierGroup.Kind.VARIANT, required=True)
            prices = [option.price for group in sizes for option in group.options.all()]
        else:
            prices = [option.get("price", 0) for group in sizes if group.get("required") for option in group["options"]]
        if prices and not attrs.get("is_combo", getattr(self.instance, "is_combo", False)):
            attrs["price"] = min(prices)
        if self.instance and self.instance in attrs.get("suggestions", []):
            raise serializers.ValidationError({"suggestions": "A dish cannot suggest itself"})

    def validate_short_code(self, code):
        code = code.strip().upper()
        if not code:
            return ""
        if not re.fullmatch(r"[A-Z0-9-]+", code):
            raise serializers.ValidationError("Use letters, numbers and dashes only")
        others = MenuItem.objects.filter(
            restaurant=self.context["request"].restaurant, short_code=code, deleted_at__isnull=True
        )
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        if taken := others.first():
            raise serializers.ValidationError(f"{taken.name} already uses the code {code}")
        return code

    def _check_offer(self, value, parts):
        start, end = value("offer_from"), value("offer_until")
        if start and end and end < start:
            raise serializers.ValidationError({"offer_until": "The last day is before the first day"})
        offer, off = value("combo_offer", MenuItem.ComboOffer.PRICE), value("combo_off", Decimal("0"))
        if offer == MenuItem.ComboOffer.PRICE:
            if value("price") is None:
                raise serializers.ValidationError({"price": "Enter the combo's price"})
            return
        if offer == MenuItem.ComboOffer.PERCENT and off > 100:
            raise serializers.ValidationError({"combo_off": "The offer cannot be more than 100%"})
        if offer == MenuItem.ComboOffer.AMOUNT:
            rows = parts if parts is not None else [
                {"item": part.item, "quantity": part.quantity} for part in self.instance.components.all()
            ]
            full = sum((row["item"].price * row.get("quantity", 1) for row in rows), Decimal("0"))
            if off > full:
                raise serializers.ValidationError({"combo_off": f"The dishes cost ₹{full} together, so the offer cannot be more"})

    def _set_offer_price(self, item):
        price = item.offer_price() if item.is_combo else item.price
        if price != item.price:
            item.price = price
            item.save(update_fields=["price", "updated_at"])

    def _combo_category(self, restaurant):
        """Combos get their own heading on the menu when none was chosen."""
        found = MenuCategory.objects.filter(restaurant=restaurant, name__iexact="combos", deleted_at__isnull=True).first()
        if found:
            return found
        slug = MenuCategorySerializer()._unique_slug("combos", restaurant)
        return MenuCategory.objects.create(restaurant=restaurant, name="Combos", slug=slug, emoji="🍱")

    def _apply_components(self, item, parts):
        if not item.is_combo:
            parts = []
        if parts is not None:
            item.components.all().delete()
            for part in parts:
                ComboComponent.objects.create(combo=item, item=part["item"], quantity=part.get("quantity", 1))
        getattr(item, "_prefetched_objects_cache", {}).pop("components", None)

    def validate_tax_rate(self, rate):
        restaurant = self.context["request"].restaurant
        unchanged = self.instance is not None and self.instance.tax_rate == rate
        if rate is not None and not unchanged and not TaxSlab.objects.filter(restaurant=restaurant, rate=rate).exists():
            raise serializers.ValidationError(f"There is no GST slab of {rate.normalize():f}%. Add it in Settings first")
        return rate

    def validate_category_ids(self, cats):
        request = self.context.get("request")
        restaurant = getattr(request, "restaurant", None) if request else None
        if restaurant is not None:
            for cat in cats:
                if cat.restaurant_id != restaurant.id:
                    raise serializers.ValidationError("Category belongs to another restaurant")
        return cats

    def validate_category(self, cat):
        if cat is None:
            return cat
        request = self.context.get("request")
        restaurant = getattr(request, "restaurant", None) if request else None
        if restaurant is not None and cat.restaurant_id != restaurant.id:
            raise serializers.ValidationError("Category belongs to another restaurant")
        return cat

    def _apply_categories(self, item, categories, primary=None):
        if categories is not None:
            item.categories.set(categories)
            if primary is None and categories:
                primary = categories[0]
        elif primary is not None:
            item.categories.add(primary)
        if primary is not None:
            if item.category_id != primary.id:
                item.category = primary
                item.save(update_fields=["category", "updated_at"])
        elif categories is not None:
            item.sync_primary_category()

    @transaction.atomic
    def create(self, validated_data):
        categories = validated_data.pop("categories", None)
        parts = validated_data.pop("components", [])
        groups = validated_data.pop("modifier_groups", [])
        primary = validated_data.get("category")
        if validated_data.get("is_combo"):
            validated_data.setdefault("price", Decimal("0"))
            if primary is None and not categories:
                primary = validated_data["category"] = self._combo_category(validated_data["restaurant"])
        if primary is None and categories:
            validated_data["category"] = categories[0]
            primary = categories[0]
        item = super().create(validated_data)
        self._apply_categories(item, categories, primary=primary)
        self._apply_components(item, parts)
        self._set_offer_price(item)
        save_modifier_groups(item, groups)
        return item

    @transaction.atomic
    def update(self, instance, validated_data):
        categories = validated_data.pop("categories", None)
        parts = validated_data.pop("components", None)
        groups = validated_data.pop("modifier_groups", None)
        primary = validated_data.get("category", serializers.empty)
        old_price = instance.price
        item = super().update(instance, validated_data)
        if groups is not None:
            save_modifier_groups(item, groups)
        self._apply_components(item, parts)
        self._set_offer_price(item)
        if item.price != old_price:
            reprice_combos(item)
        if categories is not None:
            primary_obj = None if primary is serializers.empty else primary
            self._apply_categories(item, categories, primary=primary_obj)
        elif primary is not serializers.empty and primary is not None:
            item.categories.add(primary)
            if item.category_id != primary.id:
                item.category = primary
                item.save(update_fields=["category", "updated_at"])
        return item


class PublicMenuItemSerializer(serializers.ModelSerializer):
    """What customers and partner sites may see. Never the cost, recipe or stock."""

    modifier_groups = ModifierGroupSerializer(many=True, read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True, allow_null=True)
    categories = MenuCategoryBriefSerializer(many=True, read_only=True)
    components = serializers.SerializerMethodField()
    tax_rate = serializers.SerializerMethodField()
    is_available = serializers.SerializerMethodField()

    class Meta:
        model = MenuItem
        fields = (
            "id",
            "category",
            "category_name",
            "categories",
            "name",
            "description",
            "price",
            "tax_rate",
            "is_available",
            "is_veg",
            "prep_minutes",
            "station",
            "image_url",
            "tags",
            "points",
            "modifier_groups",
            "is_combo",
            "components",
        )

    def get_is_available(self, obj):
        return not obj.not_sold_because()

    def to_representation(self, obj):
        return {**super().to_representation(obj), **combo_figures(obj)}

    def get_tax_rate(self, obj):
        """The rate this dish is billed at, after the shop's own settings."""
        from apps.orders.tax import dish_rate

        return dish_rate(obj, self.context["restaurant"])

    def get_components(self, obj):
        return [{"name": part.item.name, "quantity": part.quantity} for part in obj.components.all()]


class MenuItemNestedSerializer(serializers.ModelSerializer):
    """Nested under categories — omit recursive categories list weight if needed."""

    modifier_groups = ModifierGroupSerializer(many=True, read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True, allow_null=True)

    class Meta:
        model = MenuItem
        fields = (
            "id",
            "category",
            "category_name",
            "name",
            "description",
            "price",
            "cost",
            "is_available",
            "is_veg",
            "prep_minutes",
            "station",
            "image_url",
            "tags",
            "points",
            "modifier_groups",
        )


class MenuCategorySerializer(serializers.ModelSerializer):
    items = serializers.SerializerMethodField()
    item_count = serializers.IntegerField(read_only=True, required=False)
    slug = serializers.SlugField(required=False, allow_blank=True, max_length=80)

    class Meta:
        model = MenuCategory
        fields = (
            "id",
            "name",
            "slug",
            "emoji",
            "description",
            "sort_order",
            "is_active",
            "item_count",
            "items",
        )

    def _unique_slug(self, base: str, restaurant, exclude_id=None) -> str:
        from django.utils.text import slugify

        root = (slugify(base)[:70] or "category")
        candidate = root
        n = 2
        while True:
            # Deleted ones too: the database keeps their slug.
            qs = MenuCategory.objects.filter(restaurant=restaurant, slug=candidate)
            if exclude_id:
                qs = qs.exclude(pk=exclude_id)
            if not qs.exists():
                return candidate
            candidate = f"{root}-{n}"
            n += 1

    def validate(self, attrs):
        request = self.context.get("request")
        restaurant = getattr(request, "restaurant", None) if request else None
        name = attrs.get("name") or getattr(self.instance, "name", "") or ""
        creating = self.instance is None
        if restaurant is not None and "name" in attrs:
            attrs["name"] = name = " ".join(name.split())
            same = MenuCategory.objects.filter(restaurant=restaurant, name__iexact=name, deleted_at__isnull=True)
            if (creating or name.lower() != self.instance.name.lower()) and same.exists():
                raise serializers.ValidationError({"name": f"You already have a category called {same.first().name}"})
        # Keep existing slug on update unless client sends slug (including blank → regenerate).
        if creating or "slug" in attrs:
            slug_in = (attrs.get("slug") or "").strip() or name
            if restaurant is not None:
                attrs["slug"] = self._unique_slug(
                    slug_in,
                    restaurant,
                    exclude_id=getattr(self.instance, "pk", None),
                )
            else:
                from django.utils.text import slugify

                attrs["slug"] = slugify(slug_in)[:80] or "category"
        return attrs

    def get_items(self, obj):
        if self.context.get("include_items") is False:
            return []
        request = self.context.get("request")
        include = True
        if request is not None:
            flag = request.query_params.get("include_items", "1")
            include = flag not in {"0", "false", "False", "no"}
        if not include:
            return []
        # Prefer prefetched M2M; fall back to primary FK relation during transition.
        qs = getattr(obj, "_prefetched_objects_cache", {}).get("menu_items")
        if qs is None:
            qs = obj.menu_items.filter(deleted_at__isnull=True).prefetch_related(
                Prefetch(
                    "modifier_groups",
                    queryset=MenuModifierGroup.objects.prefetch_related("options"),
                )
            )
        return MenuItemNestedSerializer(qs, many=True, context=self.context).data


class CategoryViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "menu"
    queryset = MenuCategory.objects.annotate(
        item_count=Count(
            "menu_items",
            filter=Q(menu_items__deleted_at__isnull=True),
            distinct=True,
        )
    ).prefetch_related(
        Prefetch(
            "menu_items",
            queryset=MenuItem.objects.filter(deleted_at__isnull=True)
            .select_related("category")
            .prefetch_related(
                Prefetch(
                    "modifier_groups",
                    queryset=MenuModifierGroup.objects.prefetch_related("options"),
                )
            ),
        )
    )
    serializer_class = MenuCategorySerializer
    search_fields = ["name"]
    ordering_fields = ["sort_order", "name", "created_at"]
    ordering = ["sort_order", "name"]

    def perform_destroy(self, instance):
        instance.soft_delete()


class MenuItemViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "menu"
    queryset = with_stock_links(
        MenuItem.objects.select_related("category").prefetch_related("categories", "modifier_groups__options", "suggestions")
    )
    serializer_class = MenuItemSerializer
    filterset_fields = ["category", "is_available"]
    search_fields = ["name", "short_code"]

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "units": UnitBook()}

    def perform_destroy(self, instance):
        """Hide the dish. Past orders and reports still refer to it."""
        combos = instance.in_combos.filter(combo__deleted_at__isnull=True).values_list("combo__name", flat=True)
        if combos:
            raise serializers.ValidationError({"detail": f"Remove it from these combos first: {', '.join(combos)}"})
        instance.soft_delete()

    def get_queryset(self):
        qs = super().get_queryset()
        cat = self.request.query_params.get("category_id") or self.request.query_params.get(
            "categories"
        )
        if cat:
            qs = qs.filter(Q(categories__id=cat) | Q(category_id=cat)).distinct()
        return qs
