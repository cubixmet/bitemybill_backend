from decimal import Decimal

from django.db import transaction
from django.db.models import Prefetch
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.accounting.forms import read_request_id
from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.inventory.units import UnitBook
from apps.menu.models import MenuItem
from apps.production.models import ProductionBatch, Recipe, RecipeIngredient
from apps.production.services import finish_batch, report_balance_waste

MAX_STEPS, MAX_STEP_LENGTH = 60, 1000

COST_WRITE_FIELDS = (
    "electricity_cost",
    "gas_fuel_cost",
    "labor_cost",
    "selling_price",
)


def _membership_can(request, scope: str, action: str) -> bool:
    user = request.user
    if getattr(user, "user_kind", None) == "platform":
        return True
    membership = getattr(request, "membership", None)
    if not membership:
        return False
    return membership.has_permission(scope, action)


class IngredientSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="inventory_item.name", read_only=True)
    item_unit_cost = serializers.DecimalField(
        source="inventory_item.cost", max_digits=16, decimal_places=6, read_only=True
    )
    resolved_wastage = serializers.SerializerMethodField()
    estimated_cost = serializers.SerializerMethodField()

    class Meta:
        model = RecipeIngredient
        fields = (
            "id",
            "inventory_item",
            "item_name",
            "item_unit_cost",
            "quantity",
            "unit_code",
            "wastage_qty",
            "wastage_pct",
            "wastage_note",
            "resolved_wastage",
            "estimated_cost",
            "note",
        )
        extra_kwargs = {
            "quantity": {"min_value": Decimal("0.0001")},
            "wastage_qty": {"min_value": Decimal("0")},
            "wastage_pct": {"min_value": Decimal("0"), "max_value": Decimal("100")},
        }

    def validate(self, attrs):
        # A PATCH skips the usual check, but every line is saved whole.
        missing = [name for name in ("inventory_item", "quantity", "unit_code") if name not in attrs]
        if missing:
            raise serializers.ValidationError({name: "This field is required" for name in missing})
        try:
            UnitBook().factor(attrs["unit_code"], attrs["inventory_item"])
        except ValueError as exc:
            raise serializers.ValidationError({"unit_code": str(exc)}) from exc
        if attrs.get("wastage_qty", 0) > attrs["quantity"]:
            raise serializers.ValidationError({"wastage_qty": "Wastage cannot be more than the quantity used"})
        return attrs

    def get_resolved_wastage(self, obj):
        return obj.resolved_wastage()

    def get_estimated_cost(self, obj):
        """None when the cost is not entered or the unit does not fit."""
        item = obj.inventory_item
        if not item.cost:
            return None
        try:
            qty = self.context["units"].convert(obj.quantity, obj.unit_code, item)
        except ValueError:
            return None
        return (qty * item.cost).quantize(Decimal("0.01"))


class RecipeDishSerializer(serializers.Serializer):
    """A menu dish made from the recipe, and how much of the recipe one dish uses."""

    item = serializers.PrimaryKeyRelatedField(queryset=MenuItem.objects.filter(deleted_at__isnull=True))
    portion = serializers.DecimalField(
        max_digits=12, decimal_places=4, min_value=Decimal("0.0001"), required=False
    )


class RecipeSerializer(serializers.ModelSerializer):
    ingredients = IngredientSerializer(many=True, required=False)
    # Sent whole: a dish left out is no longer made from this recipe.
    dishes = RecipeDishSerializer(many=True, required=False, write_only=True)
    # Finished food on hand, for a recipe prepared ahead.
    ready_stock = serializers.SerializerMethodField()
    output_item_name = serializers.CharField(source="output_item.name", read_only=True, default=None)
    ingredient_cost = serializers.SerializerMethodField()
    overhead_cost = serializers.SerializerMethodField()
    total_cost = serializers.SerializerMethodField()
    cost_per_unit = serializers.SerializerMethodField()
    profit_amount = serializers.SerializerMethodField()
    profit_margin_pct = serializers.SerializerMethodField()
    # Names of ingredients that stop the cost from being worked out.
    missing_costs = serializers.SerializerMethodField()
    can_view_costs = serializers.SerializerMethodField()
    can_edit_costs = serializers.SerializerMethodField()

    class Meta:
        model = Recipe
        fields = (
            "id",
            "name",
            "category",
            "yield_qty",
            "yield_unit",
            "batch_time_mins",
            "station",
            "steps",
            "prep_type",
            "output_item",
            "output_item_name",
            "ready_stock",
            "dishes",
            "electricity_cost",
            "gas_fuel_cost",
            "labor_cost",
            "selling_price",
            "ingredient_cost",
            "overhead_cost",
            "total_cost",
            "cost_per_unit",
            "profit_amount",
            "profit_margin_pct",
            "missing_costs",
            "can_view_costs",
            "can_edit_costs",
            "ingredients",
        )
        extra_kwargs = {"yield_qty": {"min_value": Decimal("0.0001")}}

    def _can_view(self):
        request = self.context.get("request")
        if not request:
            return False
        return _membership_can(request, "recipe_costs", "View")

    def _can_edit(self):
        request = self.context.get("request")
        if not request:
            return False
        return _membership_can(request, "recipe_costs", "Edit")

    def get_ready_stock(self, obj):
        item = obj.output_item
        if obj.cooked_to_order or item is None:
            return None
        return {"quantity": item.quantity, "unit": item.unit.code}

    def get_can_view_costs(self, obj):
        return self._can_view()

    def get_can_edit_costs(self, obj):
        return self._can_edit()

    def get_ingredient_cost(self, obj):
        if not self._can_view():
            return None
        return obj.ingredient_cost(self.context["units"])

    def get_missing_costs(self, obj):
        rows = obj.ingredients.all() if self._can_view() else []
        return [ing.inventory_item.name for ing in rows if not ing.inventory_item.cost]

    def get_overhead_cost(self, obj):
        if not self._can_view():
            return None
        return obj.overhead_cost()

    def get_total_cost(self, obj):
        if not self._can_view():
            return None
        return obj.total_cost()

    def get_cost_per_unit(self, obj):
        if not self._can_view():
            return None
        yq = Decimal(obj.yield_qty or 0)
        if yq <= 0 or obj.total_cost() is None:
            return None
        return (obj.total_cost() / yq).quantize(Decimal("0.01"))

    def get_profit_amount(self, obj):
        if not self._can_view():
            return None
        return obj.profit_amount()

    def get_profit_margin_pct(self, obj):
        if not self._can_view():
            return None
        sell = Decimal(obj.selling_price or 0)
        if sell <= 0:
            return None
        profit = obj.profit_amount()
        if profit is None:
            return None
        return ((profit / sell) * Decimal("100")).quantize(Decimal("0.01"))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["dishes"] = [
            {"item": str(dish.pk), "name": dish.name, "portion": dish.recipe_portion}
            for dish in instance.menu_items.all()
            if dish.deleted_at is None
        ]
        if not self._can_view():
            for key in (
                "electricity_cost",
                "gas_fuel_cost",
                "labor_cost",
                "selling_price",
                "ingredient_cost",
                "overhead_cost",
                "total_cost",
                "cost_per_unit",
                "profit_amount",
                "profit_margin_pct",
            ):
                data[key] = None
            # Strip per-line money from ingredients for kitchen / other roles
            for row in data.get("ingredients") or []:
                row["estimated_cost"] = None
                row["item_unit_cost"] = None
        return data

    def validate_steps(self, steps):
        if not isinstance(steps, list) or not all(isinstance(step, str) for step in steps):
            raise serializers.ValidationError("Write each step as text")
        steps = [step.strip() for step in steps if step.strip()]
        if len(steps) > MAX_STEPS:
            raise serializers.ValidationError(f"A recipe can have up to {MAX_STEPS} steps")
        if any(len(step) > MAX_STEP_LENGTH for step in steps):
            raise serializers.ValidationError(f"Keep each step under {MAX_STEP_LENGTH} letters")
        return steps

    def validate_dishes(self, rows):
        request = self.context.get("request")
        if request and not _membership_can(request, "menu", "Edit"):
            raise serializers.ValidationError("Your role cannot change the menu, so it cannot connect dishes")
        dishes = [row["item"] for row in rows]
        if len(set(dishes)) != len(dishes):
            raise serializers.ValidationError("Each dish can be listed once")
        if combos := [dish.name for dish in dishes if dish.is_combo]:
            raise serializers.ValidationError(f"{', '.join(combos)} is a combo. Connect the dishes inside it")
        return rows

    def validate(self, attrs):
        request = self.context.get("request")
        touching_costs = any(f in attrs for f in COST_WRITE_FIELDS)
        if touching_costs and request and not _membership_can(request, "recipe_costs", "Edit"):
            raise serializers.ValidationError(
                {"detail": "Your role cannot edit recipe overhead costs or selling price (recipe_costs:Edit required)."}
            )
        return attrs

    def _sync_ingredients(self, recipe, ings):
        recipe.ingredients.all().delete()
        for row in ings:
            RecipeIngredient.objects.create(recipe=recipe, **row)

    def _sync_dishes(self, recipe, rows):
        """From now on a sale of these dishes takes its stock through this recipe."""
        portions = {row["item"].pk: row.get("portion", Decimal("1")) for row in rows}
        dishes = MenuItem.objects.select_for_update(of=("self",)).filter(restaurant=recipe.restaurant)
        changed = {}
        for dish in dishes.filter(recipe=recipe).exclude(pk__in=portions):
            dish.recipe, dish.recipe_portion = None, Decimal("1")
            dish.save(update_fields=["recipe", "recipe_portion", "updated_at"])
            if dish.deleted_at is None:
                changed[dish.name] = "no longer connected"
        for dish in dishes.filter(pk__in=portions):
            portion = portions[dish.pk]
            if dish.recipe_id == recipe.pk and dish.recipe_portion == portion:
                continue
            dish.recipe, dish.recipe_portion = recipe, portion
            # One source of stock for each dish, or a sale would take it twice.
            dish.stock_item, dish.stock_qty, dish.stock_unit = None, Decimal("1"), ""
            dish.save(
                update_fields=["recipe", "recipe_portion", "stock_item", "stock_qty", "stock_unit", "updated_at"]
            )
            changed[dish.name] = f"uses {portion.normalize():f} {recipe.yield_unit}"
        request = self.context.get("request")
        if changed and request:
            log_action(request, "recipe.dishes_connected", recipe, {"dishes": changed})
            # The change to the recipe itself still gets its own entry.
            getattr(request, "_request", request).activity_logged = False

    @transaction.atomic
    def create(self, validated):
        ings, dishes = validated.pop("ingredients", []), validated.pop("dishes", None)
        recipe = Recipe.objects.create(**validated)
        self._sync_ingredients(recipe, ings)
        if dishes:
            self._sync_dishes(recipe, dishes)
        return recipe

    @transaction.atomic
    def update(self, instance, validated):
        ings, dishes = validated.pop("ingredients", None), validated.pop("dishes", None)
        for k, v in validated.items():
            setattr(instance, k, v)
        instance.save()
        if ings is not None:
            self._sync_ingredients(instance, ings)
        if dishes is not None:
            self._sync_dishes(instance, dishes)
        # Forget the old ingredients and cost, so the reply shows the new ones.
        getattr(instance, "_prefetched_objects_cache", {}).clear()
        instance.__dict__.pop("_ingredient_cost_cache", None)
        return instance


class BatchSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductionBatch
        fields = (
            "id",
            "recipe",
            "product_name",
            "unit",
            "planned_qty",
            "actual_qty",
            "wastage_qty",
            "status",
            "shift",
            "staff_name",
            "note",
            "posted",
            "created_at",
        )
        # Set only by completing the batch, which is what moves the stock.
        read_only_fields = ("posted", "actual_qty", "wastage_qty")

    def validate(self, attrs):
        if self.instance and self.instance.posted and set(attrs) - {"note", "shift", "staff_name"}:
            raise serializers.ValidationError({"detail": "This batch is completed and its stock is already posted"})
        if attrs.get("status") == ProductionBatch.Status.COMPLETED:
            raise serializers.ValidationError({"status": "Use Complete so that stock is updated"})
        recipe = attrs.get("recipe")
        if recipe and recipe.cooked_to_order:
            # The sale takes the ingredients, so a batch would take them a second time.
            raise serializers.ValidationError(
                {"recipe": f"{recipe.name} is made to order, so each sale already takes its ingredients"}
            )
        return attrs


class RecipeViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "recipes"
    queryset = Recipe.objects.select_related("output_item__unit").prefetch_related(
        "ingredients__inventory_item__unit",
        "ingredients__inventory_item__packs",
        Prefetch("menu_items", queryset=MenuItem.objects.order_by("name")),
    )
    serializer_class = RecipeSerializer
    search_fields = ["name"]

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["request"] = self.request
        ctx["units"] = UnitBook()
        return ctx


class BatchViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "production"
    queryset = ProductionBatch.objects.select_related("recipe")
    serializer_class = BatchSerializer

    def perform_destroy(self, instance):
        if instance.posted:
            raise serializers.ValidationError({"detail": "This batch has moved stock, so it cannot be deleted"})
        instance.delete()

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        batch = self.get_object()
        try:
            finish_batch(
                batch,
                actual=request.data.get("actual_qty"),
                leftover=request.data.get("wastage_qty"),
                user=request.user,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "production.recorded", batch)
        return Response(BatchSerializer(batch).data)

    @action(detail=True, methods=["post"], url_path="balance-waste")
    def balance_waste(self, request, pk=None):
        """Report leftover / unsold finished food after service. It leaves stock when someone approves it."""
        batch = self.get_object()
        qty = request.data.get("quantity")
        if qty is None:
            qty = request.data.get("wastage_qty")
        try:
            report_balance_waste(
                batch,
                quantity=qty,
                user=request.user,
                note=request.data.get("note") or "",
                request_id=read_request_id(request),
            )
        except (TypeError, ValueError) as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "production.balance_waste_reported", batch)
        return Response(BatchSerializer(batch).data)
