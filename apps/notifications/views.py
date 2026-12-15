from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework import permissions, serializers
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.notifications import webpush
from apps.notifications.kinds import CUSTOMER, STAFF, staff_kinds
from apps.notifications.models import AlertChoice, Notification, PushDevice
from apps.notifications.push import send_to

SHOWN = 60
DEVICES_EACH = 10


def with_read(alerts, user):
    """Adds whether this person has read each alert."""
    read = Notification.read_by.through.objects.filter(notification=OuterRef("pk"), user=user)
    return alerts.annotate(seen=Exists(read))


def mark_read(alerts, user):
    link = Notification.read_by.through
    link.objects.bulk_create(
        [link(notification_id=pk, user_id=user.pk) for pk in alerts.values_list("pk", flat=True)],
        ignore_conflicts=True,
    )


class NotificationSerializer(serializers.ModelSerializer):
    is_read = serializers.SerializerMethodField()

    class Meta:
        model = Notification
        fields = ("id", "title", "body", "kind", "link", "is_read", "created_at")

    def get_is_read(self, alert) -> bool:
        return alert.is_read or getattr(alert, "seen", False)


class NotificationViewSet(TenantModelViewSet):
    """The alerts this person's role covers, from the last 30 days."""

    permission_classes = [HasRestaurantPermission]
    quiet = True  # reading an alert is not worth a log entry
    queryset = Notification.objects.all()
    serializer_class = NotificationSerializer
    http_method_names = ["get", "patch", "post", "head", "options"]

    def get_queryset(self):
        user = self.request.user
        mine = Q(user=user, kind__in=STAFF) | Q(user=None, kind__in=staff_kinds(getattr(self.request, "membership", None)))
        since = timezone.now() - timedelta(days=30)
        return with_read(super().get_queryset().filter(mine, created_at__gte=since), user).order_by("-created_at")

    def list(self, request, *args, **kwargs):
        return Response(self.get_serializer(self.get_queryset()[:SHOWN], many=True).data)

    def create(self, request, *args, **kwargs):
        return self.http_method_not_allowed(request)

    def partial_update(self, request, *args, **kwargs):
        """Alerts cannot be edited. A person can only mark one as read."""
        alert = self.get_object()
        if request.data.get("is_read"):
            alert.read_by.add(request.user)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=False, methods=["post"], url_path="read-all")
    def read_all(self, request):
        mark_read(self.get_queryset().filter(is_read=False, seen=False), request.user)
        return Response({"ok": True})


class AlertChoiceView(APIView):
    """Which kinds go to this person's phone and browser."""

    permission_classes = [HasRestaurantPermission]
    app = PushDevice.App.STAFF

    def kinds(self, request):
        return {code: STAFF[code] for code in staff_kinds(getattr(request, "membership", None))}

    def place(self, request):
        return request.restaurant

    def get(self, request, **kwargs):
        choice = AlertChoice.objects.filter(user=request.user, restaurant=self.place(request)).first()
        muted = choice.muted if choice else []
        return Response(
            {
                "key": webpush.public_key(),
                "devices": PushDevice.objects.filter(user=request.user, app=self.app).count(),
                "kinds": [
                    {"code": code, "label": kind.label, "hint": kind.hint, "push": code not in muted}
                    for code, kind in self.kinds(request).items()
                ],
            }
        )

    def put(self, request, **kwargs):
        code, push = request.data.get("code"), request.data.get("push")
        if code not in self.kinds(request) or not isinstance(push, bool):
            raise ValidationError({"detail": "Unknown alert"})
        choice, _ = AlertChoice.objects.get_or_create(user=request.user, restaurant=self.place(request))
        choice.muted = sorted((set(choice.muted) - {code}) | (set() if push else {code}))
        choice.save(update_fields=["muted", "updated_at"])
        return self.get(request)


class DeviceSerializer(serializers.Serializer):
    endpoint = serializers.URLField(max_length=1000)
    p256dh = serializers.CharField(max_length=120)
    auth = serializers.CharField(max_length=40)
    label = serializers.CharField(max_length=80, required=False, allow_blank=True)

    def validate_endpoint(self, value):
        if not webpush.allowed_endpoint(value):
            raise serializers.ValidationError("This browser's push service is not supported")
        return value

    def validate(self, attrs):
        try:
            webpush.check_keys(attrs["p256dh"], attrs["auth"])
        except Exception as exc:
            raise serializers.ValidationError("This browser sent keys that cannot be used") from exc
        return attrs


class DeviceView(APIView):
    """Alerts on this phone or browser: turn them on, test them, turn them off."""

    permission_classes = [permissions.IsAuthenticated]
    app = PushDevice.App.STAFF

    def place(self, request):
        return None

    def post(self, request, **kwargs):
        ser = DeviceSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = dict(ser.validated_data)
        # One browser belongs to whoever signed in last. The person before must not keep getting alerts on it.
        device, _ = PushDevice.objects.update_or_create(
            endpoint=data.pop("endpoint"),
            defaults={**data, "user": request.user, "app": self.app, "restaurant": self.place(request)},
        )
        old = PushDevice.objects.filter(user=request.user, app=self.app).order_by("-updated_at")[DEVICES_EACH:]
        PushDevice.objects.filter(pk__in=[d.pk for d in old]).delete()
        return Response({"id": str(device.pk)}, status=201)

    def delete(self, request, **kwargs):
        PushDevice.objects.filter(user=request.user, endpoint=request.data.get("endpoint") or "").delete()
        return Response(status=204)


class TestAlertView(APIView):
    """Sends one alert to the person's own devices, so they can see that it works."""

    permission_classes = [HasRestaurantPermission]

    def post(self, request):
        alert = Notification(
            restaurant=request.restaurant, title="Alerts are working", body="You will hear from us here.", link="/dashboard"
        )
        devices = PushDevice.objects.filter(user=request.user, app=PushDevice.App.STAFF)
        return Response({"sent": sum(send_to(device, alert) for device in devices)})
