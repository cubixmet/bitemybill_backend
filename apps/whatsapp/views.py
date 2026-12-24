from django.conf import settings
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.whatsapp import services
from apps.whatsapp.graph import MetaError
from apps.whatsapp.models import Connection


def is_owner(request) -> bool:
    """Only the restaurant's own owner. Cubixmet's staff may look, but never connect for a restaurant."""
    member = getattr(request, "membership", None)
    return bool(member and member.role.is_owner)


class WhatsappAPI(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "whatsapp"
    permission_action = "View"

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.restaurant is None:
            raise ValidationError({"detail": "Choose a restaurant"})
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        if not is_owner(request):
            raise PermissionDenied("Only an owner can connect or disconnect WhatsApp")
        if not services.is_open_to(request.restaurant):
            raise ValidationError({"detail": "WhatsApp is not available yet"})

    def handle_exception(self, exc):
        if isinstance(exc, MetaError):
            exc = ValidationError({"detail": str(exc)})
        return super().handle_exception(exc)

    def connection(self):
        return Connection.objects.select_related("connected_by").filter(restaurant=self.request.restaurant).first()

    def shown(self):
        conn = self.connection() or Connection()
        by = conn.connected_by
        return Response(
            {
                "ready": services.is_open_to(self.request.restaurant),
                "can_connect": is_owner(self.request),
                "status": conn.status,
                "problem": conn.problem,
                "needs_pin": conn.needs_pin,
                "number": conn.number,
                "name": conn.name,
                "quality": conn.quality,
                "connected_at": conn.connected_at,
                "connected_by": by.name if by else "",
                "checked_at": conn.checked_at,
                "last_event_at": conn.last_event_at,
            }
        )

    def log(self, action, conn, **payload):
        log_action(self.request, f"whatsapp.{action}", conn, payload, label=conn.number or "WhatsApp")


class ConnectionView(WhatsappAPI):
    def get(self, request):
        return self.shown()

    def delete(self, request):
        conn = self.connection()
        if conn and conn.token:
            self.log("disconnected", conn, number=conn.number)
            services.disconnect(conn)
        return self.shown()


class StartView(WhatsappAPI):
    def post(self, request):
        return Response(
            {
                "attempt": services.begin(request.restaurant, request.user),
                "app_id": settings.WHATSAPP_APP_ID,
                "config_id": settings.WHATSAPP_CONFIG_ID,
                "version": settings.WHATSAPP_GRAPH_VERSION,
            }
        )


class ConnectSerializer(serializers.Serializer):
    attempt = serializers.UUIDField()
    code = serializers.CharField(max_length=2000)
    account_id = serializers.RegexField(r"^\d{1,40}$", required=False, allow_blank=True, default="")
    phone_number_id = serializers.RegexField(r"^\d{1,40}$", required=False, allow_blank=True, default="")


class ConnectView(WhatsappAPI):
    def post(self, request):
        ser = ConnectSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        conn = services.connect(request.restaurant, request.user, **ser.validated_data)
        self.log("connected", conn, number=conn.number, status=conn.get_status_display())
        return self.shown()


class CheckSerializer(serializers.Serializer):
    pin = serializers.RegexField(
        r"^\d{6}$", required=False, allow_blank=True, default="", error_messages={"invalid": "The PIN has 6 digits"}
    )


class CheckView(WhatsappAPI):
    """Finish what is left of connecting, and ask Meta how the number is doing."""

    def post(self, request):
        ser = CheckSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        conn = self.connection()
        if conn is None or not conn.token:
            raise ValidationError({"detail": "Connect WhatsApp first"})
        services.finish(conn, **ser.validated_data)
        return self.shown()
