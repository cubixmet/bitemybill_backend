from datetime import date, timedelta

from django.utils import timezone
from rest_framework import parsers, serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.restaurants.models import RestaurantMembership
from apps.todos.models import Routine, Todo
from apps.todos.routines import follow_change, make_due, progress


def _can_assign_others(request) -> bool:
    """Owners/managers (or anyone with users:Edit) may assign todos to other staff."""
    if getattr(request.user, "user_kind", None) == "platform":
        return True
    membership = getattr(request, "membership", None)
    if not membership:
        return False
    return membership.has_permission("users", "Edit")


def _day(params, name) -> date:
    try:
        return date.fromisoformat(params[name])
    except ValueError as exc:
        raise serializers.ValidationError({name: "Enter a date as YYYY-MM-DD"}) from exc


class TodoSerializer(serializers.ModelSerializer):
    assigned_to_name = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    frequency = serializers.CharField(source="routine.frequency", read_only=True, default="")
    completed_by_name = serializers.CharField(source="completed_by.name", read_only=True, default="")
    overdue = serializers.SerializerMethodField()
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
            "routine",
            "routine_day",
            "frequency",
            "completed_by_name",
            "overdue",
            "image",
            "image_url",
            "clear_image",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("completed_at", "created_at", "updated_at", "image_url", "routine", "routine_day")
        extra_kwargs = {
            "image": {"required": False, "allow_null": True, "write_only": True},
        }

    def get_overdue(self, obj):
        return bool(obj.status == Todo.Status.OPEN and obj.due_at and obj.due_at < timezone.now())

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
        status = validated_data.get("status", instance.status)
        if status != instance.status:
            done = status == Todo.Status.DONE
            instance.completed_at = timezone.now() if done else None
            instance.completed_by = self.context["request"].user if done else None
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
    queryset = Todo.objects.select_related("assigned_to", "completed_by", "routine")
    serializer_class = TodoSerializer
    parser_classes = [parsers.JSONParser, parsers.MultiPartParser, parsers.FormParser]
    filterset_fields = ["status", "priority", "alarm_enabled", "assigned_to", "routine", "routine__frequency"]
    search_fields = ["title", "notes"]

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["request"] = self.request
        return ctx

    def list(self, request, *args, **kwargs):
        make_due(request.restaurant)
        return super().list(request, *args, **kwargs)

    def filter_queryset(self, queryset):
        """`kind=once` leaves routine tasks out and `kind=routine` shows only them. `from` and `to` pick their days."""
        rows, params = super().filter_queryset(queryset), self.request.query_params
        if self.action == "list":
            if params.get("kind") in ("once", "routine"):
                rows = rows.filter(routine__isnull=params["kind"] == "once")
            for name, look in (("from", "gte"), ("to", "lte")):
                if params.get(name):
                    rows = rows.filter(**{f"routine_day__{look}": _day(params, name)})
        return rows

    def _check_routine(self, todo, *, changing):
        """Routine work belongs to whoever set it up. Others only mark it, and only when it is theirs to do."""
        if todo.routine_id is None or _can_assign_others(self.request):
            return
        if changing:
            raise PermissionDenied("Only a manager can change a routine task. You can mark it as done")
        if todo.assigned_to_id and todo.assigned_to_id != self.request.user.id:
            raise PermissionDenied(f"This task is for {todo.assigned_to.name}")

    def perform_destroy(self, instance):
        self._check_routine(instance, changing=True)
        if instance.routine_id:
            # Kept as skipped, so the history has no holes and it is not made again.
            instance.status = Todo.Status.CANCELLED
            instance.save(update_fields=["status", "updated_at"])
        else:
            instance.delete()

    def perform_create(self, serializer):
        kwargs = {"restaurant": self.request.restaurant, "created_by": self.request.user}
        if not serializer.validated_data.get("assigned_to"):
            kwargs["assigned_to"] = self.request.user
        serializer.save(**kwargs)
        log_action(self.request, "todos.created", serializer.instance)

    def perform_update(self, serializer):
        self._check_routine(serializer.instance, changing=set(self.request.data) != {"status"})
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
        self._check_routine(todo, changing=False)
        if todo.status != Todo.Status.DONE:
            # Pressed twice, or by two people: the first one did it.
            todo.status, todo.completed_at, todo.completed_by = Todo.Status.DONE, timezone.now(), request.user
            todo.alarm_enabled = False
            todo.save(update_fields=["status", "completed_at", "completed_by", "alarm_enabled", "updated_at"])
        return Response(TodoSerializer(todo, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        todo = self.get_object()
        self._check_routine(todo, changing=False)
        todo.status, todo.completed_at, todo.completed_by = Todo.Status.OPEN, None, None
        todo.save(update_fields=["status", "completed_at", "completed_by", "updated_at"])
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


class RoutineSerializer(serializers.ModelSerializer):
    weekdays = serializers.ListField(child=serializers.IntegerField(min_value=0, max_value=6), required=False)
    assigned_to_name = serializers.CharField(source="assigned_to.name", read_only=True, default="")
    priority = serializers.ChoiceField(choices=Todo.Priority.choices, required=False)

    class Meta:
        model = Routine
        fields = (
            "id", "title", "notes", "priority", "frequency", "weekdays", "month_day", "due_time",
            "assigned_to", "assigned_to_name", "starts_on", "ends_on", "is_active", "created_at",
        )  # fmt: skip
        extra_kwargs = {"month_day": {"min_value": 1, "max_value": 31}}

    # The same rule as for a single task: only active staff of this restaurant.
    validate_assigned_to = TodoSerializer.validate_assigned_to

    def validate(self, attrs):
        def value(name, default=None):
            return attrs.get(name, getattr(self.instance, name, default))

        if "weekdays" in attrs:
            attrs["weekdays"] = sorted(set(attrs["weekdays"]))
        if value("frequency") == Routine.Frequency.WEEKLY and not value("weekdays"):
            raise serializers.ValidationError({"weekdays": "Choose at least one day of the week"})
        starts, ends = value("starts_on"), value("ends_on")
        if starts and ends and ends < starts:
            raise serializers.ValidationError({"ends_on": "The last day is before the first day"})
        return attrs


class RoutineViewSet(TenantModelViewSet):
    """Work that comes back every day, week or month. Managers set it up and everyone sees it."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "todos"
    queryset = Routine.objects.select_related("assigned_to")
    serializer_class = RoutineSerializer
    filterset_fields = ["frequency", "is_active"]
    search_fields = ["title", "notes"]
    ordering = ["frequency", "due_time", "title"]

    def check_permissions(self, request):
        super().check_permissions(request)
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _can_assign_others(request):
            raise PermissionDenied("Only a manager can set up routine tasks")

    def perform_create(self, serializer):
        super().perform_create(serializer)
        make_due(self.request.restaurant)

    def perform_update(self, serializer):
        follow_change(serializer.save())

    def perform_destroy(self, instance):
        """The tasks it made stay in the history."""
        instance.deleted_at = timezone.now()
        instance.save(update_fields=["deleted_at", "updated_at"])
        follow_change(instance)

    @action(detail=False, methods=["get"])
    def progress(self, request):
        """`from` and `to` are days. Left out, the last 7 days."""
        make_due(request.restaurant)
        params, today = request.query_params, timezone.localdate()
        end = _day(params, "to") if params.get("to") else today
        start = _day(params, "from") if params.get("from") else end - timedelta(days=6)
        if start > end or (end - start).days > 366:
            raise serializers.ValidationError({"from": "Choose up to one year, with the first day first"})
        return Response(progress(request.restaurant, start, end))
