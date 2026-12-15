from datetime import timedelta

from django.utils import timezone
from rest_framework import parsers, serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.restaurants.models import RestaurantMembership
from apps.todos.models import Todo


def _can_assign_others(request) -> bool:
    """Owners/managers (or anyone with users:Edit) may assign todos to other staff."""
    if getattr(request.user, "user_kind", None) == "platform":
        return True
    membership = getattr(request, "membership", None)
    if not membership:
        return False
    if membership.role.code in ("owner", "manager"):
        return True
    return membership.has_permission("users", "Edit")


class TodoSerializer(serializers.ModelSerializer):
    assigned_to_name = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    clear_image = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = Todo
        fields = (
            "id",
            "title",
            "notes",
            "status",
            "priority",
            "due_at",
            "remind_at",
            "alarm_enabled",
            "completed_at",
            "assigned_to",
            "assigned_to_name",
            "image",
            "image_url",
            "clear_image",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("completed_at", "created_at", "updated_at", "image_url")
        extra_kwargs = {
            "image": {"required": False, "allow_null": True, "write_only": True},
        }

    def get_assigned_to_name(self, obj):
        u = obj.assigned_to
        if not u:
            return ""
        return getattr(u, "display_name", None) or getattr(u, "name", None) or getattr(u, "email", "") or str(u.pk)

    def get_image_url(self, obj):
        if not obj.image:
            return ""
        request = self.context.get("request")
        url = obj.image.url
        if request is not None:
            return request.build_absolute_uri(url)
        return url

    def validate_image(self, image):
        if not image:
            return image
        limit = 5 * 1024 * 1024
        size = getattr(image, "size", 0) or 0
        if size > limit:
            raise serializers.ValidationError("Image must be 5 MB or smaller")
        content_type = getattr(image, "content_type", "") or ""
        if content_type and not content_type.startswith("image/"):
            raise serializers.ValidationError("Only image files are allowed")
        try:
            from PIL import Image

            image.seek(0)
            with Image.open(image) as img:
                img.verify()
            image.seek(0)
        except Exception as exc:
            raise serializers.ValidationError("File is not a valid image") from exc
        return image

    def validate_assigned_to(self, user):
        if user is None:
            return user
        request = self.context.get("request")
        restaurant = getattr(request, "restaurant", None) if request else None
        if not restaurant:
            raise serializers.ValidationError("Restaurant context required")
        if not RestaurantMembership.objects.filter(
            restaurant=restaurant, user=user, is_active=True
        ).exists():
            raise serializers.ValidationError("Assignee must be an active staff member of this restaurant")
        if request and user.id != request.user.id and not _can_assign_others(request):
            raise serializers.ValidationError("You can only assign todos to yourself")
        return user

    def update(self, instance, validated_data):
        clear_image = validated_data.pop("clear_image", False)
        image = validated_data.get("image", serializers.empty)
        instance = super().update(instance, validated_data)
        if clear_image and image is serializers.empty:
            if instance.image:
                instance.image.delete(save=False)
            instance.image = None
            instance.save(update_fields=["image", "updated_at"])
        return instance

    def create(self, validated_data):
        validated_data.pop("clear_image", None)
        return super().create(validated_data)


class TodoViewSet(TenantModelViewSet):
    """
    Free restaurant todos. Alarm scheduling is done on-device (shell Notification API /
    Expo local notifications) — the API only stores remind_at; no third-party push.
    """

    permission_classes = [HasRestaurantPermission]
    permission_scope = "todos"
    queryset = Todo.objects.select_related("assigned_to")
    serializer_class = TodoSerializer
    parser_classes = [parsers.JSONParser, parsers.MultiPartParser, parsers.FormParser]
    filterset_fields = ["status", "priority", "alarm_enabled", "assigned_to"]
    search_fields = ["title", "notes"]

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["request"] = self.request
        return ctx

    def perform_create(self, serializer):
        kwargs = {"restaurant": self.request.restaurant, "created_by": self.request.user}
        if not serializer.validated_data.get("assigned_to"):
            kwargs["assigned_to"] = self.request.user
        serializer.save(**kwargs)
        log_action(self.request, "todos.created", serializer.instance)

    def perform_update(self, serializer):
        serializer.save()
        log_action(self.request, "todos.updated", serializer.instance)

    @action(detail=False, methods=["get"])
    def assignees(self, request):
        """Staff options for the assign picker. Self always; others if permitted."""
        restaurant = request.restaurant
        can_others = _can_assign_others(request)
        memberships = (
            RestaurantMembership.objects.filter(restaurant=restaurant, is_active=True)
            .select_related("user", "role")
            .order_by("user__display_name", "user__email")
        )
        if not can_others:
            memberships = memberships.filter(user=request.user)

        rows = []
        for mem in memberships:
            u = mem.user
            rows.append(
                {
                    "id": str(u.id),
                    "name": getattr(u, "display_name", None) or getattr(u, "name", None) or u.email,
                    "email": u.email,
                    "role": mem.role.code,
                    "role_name": mem.role.name,
                    "is_self": u.id == request.user.id,
                }
            )
        # Ensure current user is present even if membership query edge-case
        if not any(r["is_self"] for r in rows):
            rows.insert(
                0,
                {
                    "id": str(request.user.id),
                    "name": getattr(request.user, "display_name", None)
                    or getattr(request.user, "name", None)
                    or request.user.email,
                    "email": request.user.email,
                    "role": getattr(getattr(request, "membership", None), "role", None)
                    and request.membership.role.code
                    or "",
                    "role_name": getattr(getattr(request, "membership", None), "role", None)
                    and request.membership.role.name
                    or "",
                    "is_self": True,
                },
            )
        return Response({"can_assign_others": can_others, "assignees": rows})

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        todo = self.get_object()
        todo.status = Todo.Status.DONE
        todo.completed_at = timezone.now()
        todo.alarm_enabled = False
        todo.save(update_fields=["status", "completed_at", "alarm_enabled", "updated_at"])
        return Response(TodoSerializer(todo, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        todo = self.get_object()
        todo.status = Todo.Status.OPEN
        todo.completed_at = None
        todo.save(update_fields=["status", "completed_at", "updated_at"])
        return Response(TodoSerializer(todo, context=self.get_serializer_context()).data)

    @action(detail=False, methods=["get"])
    def upcoming_alarms(self, request):
        """Open todos with a future (or recent) remind_at — clients re-arm local alarms from this."""
        now = timezone.now()
        qs = (
            self.get_queryset()
            .filter(status=Todo.Status.OPEN, alarm_enabled=True, remind_at__isnull=False)
            .filter(remind_at__gte=now - timedelta(hours=1))
            .order_by("remind_at")[:100]
        )
        return Response(TodoSerializer(qs, many=True, context=self.get_serializer_context()).data)
