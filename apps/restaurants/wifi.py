"""The page a guest sees after joining the restaurant's Wi-Fi. What each router needs is in wifi_routers.py."""

import re
from io import BytesIO
from urllib.parse import urlsplit

from django.db import transaction
from django.db.models import F, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import parsers, permissions, serializers
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.common.audit import client_ip, log_action
from apps.common.permissions import HasRestaurantPermission
from apps.restaurants.models import Restaurant, WifiGuest, WifiPortal, WifiPortalDay
from apps.restaurants.wifi_routers import ROUTERS, Place, guides, router_for

LIMIT = 8 * 1024 * 1024
HOST = re.compile(r"^(?=.{1,120}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")
EVENTS = ("opened", "connected", "menu")


def page_url(restaurant) -> str:
    return f"{restaurant.pwa_url}/wifi"


def place_of(restaurant, request) -> Place:
    """The addresses for the router. Pictures of dishes may be on other sites, and must open before the guest is online."""
    pictures = restaurant.menu_menuitems.filter(deleted_at__isnull=True, is_available=True).exclude(image_url="")
    hosts = [restaurant.pwa_host, request.get_host().split(":")[0]]
    hosts += sorted({urlsplit(url).hostname or "" for url in pictures.values_list("image_url", flat=True)} - {""})[:10]
    # A name goes into router commands, so only real host names may pass.
    hosts = tuple(dict.fromkeys(host for host in hosts if HOST.match(host)))
    notice = f"https://{request.get_host()}/api/v1/storefront/{restaurant.slug}/wifi/notice/"
    return Place(page_url(restaurant), notice, hosts)


def agreement(restaurant) -> str:
    return f"{restaurant.name} may send me offers and news on this number."


# ---- for the restaurant ----


class WifiPortalSerializer(serializers.ModelSerializer):
    class Meta:
        model = WifiPortal
        fields = (
            "is_enabled", "headline", "message", "offer_title", "offer_text", "color", "show_combos", "ask_contact",
            "router", "router_address",
        )  # fmt: skip

    def validate_color(self, value):
        if value and not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            raise serializers.ValidationError("Choose a colour")
        return value.lower()

    def validate_router(self, value):
        if value not in ROUTERS:
            raise serializers.ValidationError("Choose a router from the list")
        return value

    def validate_router_address(self, value):
        value = value.strip().lower()
        if value and not HOST.match(value):
            raise serializers.ValidationError("Enter only the address, like 10.5.50.1 or hotspot.lan")
        return value

    def validate(self, attrs):
        now = lambda name: attrs.get(name, getattr(self.instance, name))  # noqa: E731
        if now("is_enabled") and router_for(now("router")).wants_address and not now("router_address"):
            raise serializers.ValidationError({"router_address": "Enter the HotSpot address of the router. The Connect button needs it"})
        return attrs


class WifiSettingsAPI(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "online"

    def get_permissions(self):
        self.permission_action = "View" if self.request.method in ("GET", "HEAD", "OPTIONS") else "Edit"
        return super().get_permissions()

    def portal(self):
        return WifiPortal.objects.get_or_create(restaurant=self.request.restaurant)[0]


class WifiPortalView(WifiSettingsAPI):
    def get(self, request):
        r, portal = request.restaurant, self.portal()
        since = timezone.localdate() - timezone.timedelta(days=29)
        days = WifiPortalDay.objects.filter(restaurant=r, day__gte=since)
        totals = days.aggregate(**{name: Sum(name, default=0) for name in EVENTS})
        return Response(
            {
                **WifiPortalSerializer(portal).data,
                "cover": cover_url(portal),
                "url": page_url(r),
                "agreement": agreement(r),
                "routers": guides(place_of(r, request)),
                "last_30_days": {**totals, "guests": WifiGuest.objects.filter(restaurant=r, agreed_at__date__gte=since).count()},
            }
        )

    def patch(self, request):
        ser = WifiPortalSerializer(self.portal(), data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        log_action(request, "wifi.page_changed", request.restaurant, dict(ser.validated_data))
        return self.get(request)


class WifiCoverView(WifiSettingsAPI):
    parser_classes = [parsers.MultiPartParser]

    def put(self, request):
        upload = request.FILES.get("image")
        if upload is None:
            raise serializers.ValidationError({"image": "Choose a picture"})
        if upload.size > LIMIT:
            raise serializers.ValidationError({"image": "The picture must be 8 MB or smaller"})
        portal = self.portal()
        portal.cover = small_photo(upload)
        portal.save(update_fields=["cover", "updated_at"])
        log_action(request, "wifi.picture_changed", request.restaurant)
        return Response({"cover": cover_url(portal)})

    def delete(self, request):
        portal = self.portal()
        portal.cover = None
        portal.save(update_fields=["cover", "updated_at"])
        log_action(request, "wifi.picture_removed", request.restaurant)
        return Response(status=204)


class WifiGuestsView(WifiSettingsAPI):
    """People who asked for offers. Their numbers are customer details, so that permission counts here."""

    permission_scope = "customers"

    def get(self, request):
        rows = WifiGuest.objects.filter(restaurant=request.restaurant)[:1000]
        return Response([{"id": str(g.pk), "name": g.name, "phone": g.phone, "agreed_at": g.agreed_at} for g in rows])

    def delete(self, request, pk):
        guest = get_object_or_404(WifiGuest, restaurant=request.restaurant, pk=pk)
        guest.delete()
        log_action(request, "wifi.guest_removed", request.restaurant)
        return Response(status=204)


def small_photo(upload) -> bytes:
    """Small enough for a weak connection, without the photo's own hidden details such as where it was taken."""
    from PIL import Image, ImageOps

    try:
        with Image.open(upload) as found:
            if found.width * found.height > 40_000_000:
                raise serializers.ValidationError({"image": "This picture is too large. Use one under 40 megapixels"})
            picture = ImageOps.exif_transpose(found).convert("RGBA")
    except serializers.ValidationError:
        raise
    except Exception as exc:
        raise serializers.ValidationError({"image": "This file is not a picture"}) from exc
    page = Image.new("RGBA", picture.size, "white")
    page.alpha_composite(picture)
    page.thumbnail((1200, 900))
    out = BytesIO()
    page.convert("RGB").save(out, "JPEG", quality=78, optimize=True, progressive=True)
    return out.getvalue()


def cover_url(portal) -> str:
    """Without the server's name: the app knows it, and behind a proxy we may see the wrong one."""
    if not portal.cover:
        return ""
    return f"/storefront/{portal.restaurant.slug}/wifi/cover/?v={int(portal.updated_at.timestamp())}"


# ---- for the guest, without a login ----


class WifiThrottle(SimpleRateThrottle):
    """All guests of a restaurant share one internet address, so the limits are for a full house, not for one person."""

    def __init__(self):
        pass  # the rate belongs to the page that is asked for

    def allow_request(self, request, view):
        self.scope, self.rate = view.limit
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": f"{view.kwargs['slug']}-{client_ip(request)}"}


class GuestAPI(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def shop(self):
        return get_object_or_404(Restaurant, slug=self.kwargs["slug"], is_archived=False)

    def portal(self):
        """The page of this restaurant, when it is switched on."""
        portal = WifiPortal.objects.select_related("restaurant").filter(restaurant=self.shop(), is_enabled=True).first()
        if portal is None:
            raise Http404
        return portal


class GuestWifiView(GuestAPI):
    def get(self, request, slug):
        shop = self.shop()
        portal = WifiPortal.objects.filter(restaurant=shop, is_enabled=True).first()
        if portal is None:
            return Response({"enabled": False, "name": shop.name})
        return Response(
            {
                "enabled": True,
                "name": shop.name,
                "headline": portal.headline or f"Welcome to {shop.name}",
                "message": portal.message or shop.description,
                "offer_title": portal.offer_title,
                "offer_text": portal.offer_text,
                "color": portal.color,
                "cover": cover_url(portal),
                "combos": combos(shop) if portal.show_combos else [],
                "agreement": agreement(shop) if portal.ask_contact else "",
                "connect_url": router_for(portal.router).connect_url(portal.router_address),
                "address": page_url(shop).removesuffix("/wifi"),
            }
        )


def combos(shop) -> list:
    from apps.menu.views import combo_figures

    today = timezone.localdate()
    rows = (
        shop.menu_menuitems.filter(is_combo=True, is_available=True, deleted_at__isnull=True)
        .exclude(offer_from__gt=today)
        .exclude(offer_until__lt=today)
        .prefetch_related("components__item")
        .order_by("name")[:6]
    )
    return [
        {"id": str(dish.pk), "name": dish.name, "price": dish.price, "image": dish.image_url, "saving": combo_figures(dish)["saving"]}
        for dish in rows
    ]


class GuestCoverView(GuestAPI):
    def get(self, request, slug):
        portal = WifiPortal.objects.filter(restaurant=self.shop()).first()
        if portal is None or not portal.cover:
            raise Http404
        res = HttpResponse(bytes(portal.cover), content_type="image/jpeg")
        res["Cache-Control"] = "public, max-age=604800"
        return res


class CaptiveJSONRenderer(JSONRenderer):
    media_type = "application/captive+json"
    charset = None


class GuestNoticeView(GuestAPI):
    """For DHCP option 114 (RFC 8908): this network has no sign-in page, but here is a page about the place."""

    renderer_classes = [CaptiveJSONRenderer]

    def perform_content_negotiation(self, request, force=False):
        return CaptiveJSONRenderer(), CaptiveJSONRenderer.media_type

    def get(self, request, slug):
        portal = WifiPortal.objects.filter(restaurant=self.shop(), is_enabled=True, router="option114").first()
        body = {"captive": False, **({"venue-info-url": page_url(portal.restaurant)} if portal else {})}
        return Response(body, headers={"Cache-Control": "private, no-store"})


class GuestVisitView(GuestAPI):
    throttle_classes = [WifiThrottle]
    limit = ("wifi_visit", "2000/hour")

    def post(self, request, slug):
        event = request.data.get("event")
        if event not in EVENTS:
            raise serializers.ValidationError({"event": "Unknown event"})
        portal = self.portal()
        day, _ = WifiPortalDay.objects.get_or_create(restaurant=portal.restaurant, day=timezone.localdate())
        WifiPortalDay.objects.filter(pk=day.pk).update(**{event: F(event) + 1})
        return Response(status=204)


class GuestContactSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120)
    phone = serializers.RegexField(r"^\+?[\d\s-]{10,16}$", error_messages={"invalid": "Enter a 10 digit mobile number"})
    agree = serializers.BooleanField()

    def validate_phone(self, value):
        digits = "".join(c for c in value if c.isdigit())
        if len(digits) < 10:
            raise serializers.ValidationError("Enter a 10 digit mobile number")
        return digits[-10:]

    def validate_agree(self, value):
        if not value:
            raise serializers.ValidationError("Tick the box if you want offers")
        return value


class GuestContactView(GuestAPI):
    """Wants to hear about offers. Never needed to go online. The answer is the same for a number we already have."""

    throttle_classes = [WifiThrottle]
    limit = ("wifi_contact", "120/hour")

    @transaction.atomic
    def post(self, request, slug):
        portal = self.portal()
        if not portal.ask_contact:
            raise Http404
        ser = GuestContactSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        WifiGuest.objects.get_or_create(
            restaurant=portal.restaurant,
            phone=ser.validated_data["phone"],
            defaults={"name": ser.validated_data["name"], "agreed_to": agreement(portal.restaurant), "agreed_at": timezone.now()},
        )
        return Response({"ok": True}, status=201)
