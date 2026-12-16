"""Token-authenticated data API for manually designed restaurant websites."""

from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.audit import log_action
from apps.menu.models import MenuCategory, MenuItem
from apps.menu.views import MenuCategorySerializer, PublicMenuItemSerializer
from apps.orders.models import Order
from apps.orders.services import create_order
from apps.orders.tax import public_tax_settings
from apps.orders.views import OrderSerializer
from apps.restaurants.partner_auth import HasStorefrontScope, IsStorefrontAPIToken, StorefrontAPITokenAuthentication


class PartnerAPIMixin:
    authentication_classes = [StorefrontAPITokenAuthentication]
    permission_classes = [IsStorefrontAPIToken, HasStorefrontScope]


class PartnerRestaurantView(PartnerAPIMixin, APIView):
    partner_scope = "restaurant"

    def get(self, request):
        r = request.restaurant
        settings_obj = getattr(r, "settings", None)
        return Response(
            {
                "id": str(r.id),
                "name": r.name,
                "slug": r.slug,
                "description": r.description,
                "address": r.address,
                "phone": r.phone,
                "theme": r.theme,
                "pwa_url": r.pwa_url,
                "custom_domain": r.custom_domain,
                "settings": {
                    **public_tax_settings(r),
                    "delivery_fee": settings_obj.delivery_fee if settings_obj else 40,
                    "packaging_fee": settings_obj.packaging_fee if settings_obj else 15,
                    "min_order": settings_obj.min_order if settings_obj else 300,
                    "opening_time": settings_obj.opening_time if settings_obj else "11:00",
                    "closing_time": settings_obj.closing_time if settings_obj else "23:00",
                },
            }
        )


class PartnerMenuView(PartnerAPIMixin, APIView):
    partner_scope = "menu"

    def get(self, request):
        r = request.restaurant
        cats = MenuCategory.objects.filter(restaurant=r, deleted_at__isnull=True, is_active=True)
        items = (
            MenuItem.objects.filter(restaurant=r, deleted_at__isnull=True)
            .select_related("category")
            .prefetch_related("categories", "modifier_groups__options", "components__item")
        )
        return Response(
            {
                "categories": MenuCategorySerializer(
                    cats, many=True, context={"include_items": False}
                ).data,
                "items": PublicMenuItemSerializer(items, many=True, context={"restaurant": r}).data,
            }
        )


class PartnerOrdersView(PartnerAPIMixin, APIView):
    partner_scope = "orders"

    def post(self, request):
        r = request.restaurant
        data = dict(request.data)
        # The restaurant's own steps set these. An order that starts "completed" would never take stock.
        for name in ("request_id", "status", "number"):
            data.pop(name, None)
        data.setdefault("channel", Order.Channel.PWA)
        data.setdefault("order_type", Order.Type.DELIVERY)
        order = create_order(restaurant=r, user=None, data=data)
        log_action(request, "order.placed_by_partner", order, {"total": order.total})
        return Response(OrderSerializer(order).data, status=201)


class PartnerLoyaltyView(PartnerAPIMixin, APIView):
    partner_scope = "loyalty"

    def get(self, request):
        from apps.loyalty.services import catalogue

        return Response(catalogue(request.restaurant))
