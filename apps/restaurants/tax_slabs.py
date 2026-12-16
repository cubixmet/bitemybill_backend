"""Adding, changing and removing a restaurant's GST slabs. Bills already made keep their own rate."""

from django.db import transaction
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.menu.models import MenuItem
from apps.restaurants.models import RestaurantSettings, TaxSlab


def _dishes(slab):
    return MenuItem.objects.filter(restaurant_id=slab.restaurant_id, tax_rate=slab.rate, deleted_at__isnull=True)


class TaxSlabSerializer(serializers.ModelSerializer):
    name = serializers.CharField(max_length=40, required=False, allow_blank=True)
    is_default = serializers.SerializerMethodField()
    # Dishes that were given this rate by name. Dishes on the shop's usual rate are not counted.
    dishes = serializers.SerializerMethodField()

    class Meta:
        model = TaxSlab
        fields = ("id", "name", "rate", "is_default", "dishes")
        extra_kwargs = {"rate": {"min_value": 0, "max_value": 100}}

    def get_is_default(self, slab):
        return slab.rate == slab.restaurant.settings.tax_rate

    def get_dishes(self, slab):
        return _dishes(slab).count()

    def validate(self, attrs):
        restaurant = self.context["request"].restaurant
        others = TaxSlab.objects.filter(restaurant=restaurant)
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        if "rate" in attrs and others.filter(rate=attrs["rate"]).exists():
            raise serializers.ValidationError({"rate": f"You already have a slab of {attrs['rate'].normalize():f}%"})
        return attrs

    def create(self, validated):
        validated["name"] = validated.get("name") or TaxSlab.usual_name(validated["rate"])
        return super().create(validated)

    def update(self, slab, validated):
        """Dishes on this slab, and the shop if it is the default, move to the new rate with it."""
        old, new = slab.rate, validated.get("rate", slab.rate)
        shop = RestaurantSettings.objects.select_for_update().get(restaurant_id=slab.restaurant_id)
        if "name" in validated and not validated["name"]:
            validated["name"] = TaxSlab.usual_name(new)
        elif "name" not in validated and slab.name == TaxSlab.usual_name(old):
            validated["name"] = TaxSlab.usual_name(new)
        dishes = _dishes(slab)
        if new != old:
            dishes.update(tax_rate=new)
        slab = super().update(slab, validated)
        if new != old and shop.tax_rate == old:
            shop.tax_rate = new
            shop.save(update_fields=["tax_rate", "updated_at"])
        slab.restaurant.settings = shop
        return slab


class TaxSlabViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "settings"
    queryset = TaxSlab.objects.select_related("restaurant__settings").order_by("rate")
    serializer_class = TaxSlabSerializer
    filter_backends = []

    def perform_destroy(self, slab):
        if slab.rate == slab.restaurant.settings.tax_rate:
            raise serializers.ValidationError({"detail": "This is the usual rate. Make another slab the usual one first"})
        if used := _dishes(slab).count():
            raise serializers.ValidationError(
                {"detail": f"{used} {'dish uses' if used == 1 else 'dishes use'} this slab. Move them to another one first"}
            )
        slab.delete()

    @action(detail=True, methods=["post"], url_path="make-default", permission_action="Edit")
    def make_default(self, request, pk=None):
        slab = self.get_object()
        with transaction.atomic():
            shop = RestaurantSettings.objects.select_for_update().get(restaurant=request.restaurant)
            old, shop.tax_rate = shop.tax_rate, slab.rate
            shop.save(update_fields=["tax_rate", "updated_at"])
        slab.restaurant.settings = shop
        if old != slab.rate:
            log_action(request, "tax_slab.made_default", slab, {"changes": {"tax_rate": [old, slab.rate]}})
        return Response(self.get_serializer(slab).data)
