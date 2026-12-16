from django.core.exceptions import ValidationError as BadValue
from django.db import transaction
from django.db.models import Model, ProtectedError
from rest_framework.exceptions import ValidationError
from rest_framework.viewsets import ModelViewSet

from apps.common.audit import ActivityMixin


def reject_other_restaurants(data, restaurant, field=""):
    """Refuse any linked record (also inside nested lines) that another restaurant owns."""
    if isinstance(data, dict):
        for key, value in data.items():
            reject_other_restaurants(value, restaurant, key)
    elif isinstance(data, (list, tuple, set)):
        for value in data:
            reject_other_restaurants(value, restaurant, field)
    elif isinstance(data, Model):
        owner = getattr(data, "restaurant_id", None)
        if owner and owner != getattr(restaurant, "id", None):
            raise ValidationError({field or "detail": "This does not belong to this restaurant"})


class TenantModelViewSet(ActivityMixin, ModelViewSet):
    permission_scope = None
    permission_action = None
    filterset_fields = []
    search_fields = []
    ordering_fields = ["created_at"]
    ordering = ["-created_at"]

    def get_serializer(self, *args, **kwargs):
        serializer = super().get_serializer(*args, **kwargs)
        # Runs as part of is_valid(), so views with their own perform_create are covered too.
        child = getattr(serializer, "child", None) or serializer
        validate = child.validate

        def validate_with_owner(attrs):
            reject_other_restaurants(attrs, getattr(self.request, "restaurant", None))
            return validate(attrs)

        child.validate = validate_with_owner
        return serializer

    def get_queryset(self):
        qs = super().get_queryset()
        restaurant = getattr(self.request, "restaurant", None)
        if restaurant is None:
            return qs.none()
        field_names = {f.name for f in qs.model._meta.fields}
        if "restaurant" in field_names:
            qs = qs.filter(restaurant=restaurant)
        if "deleted_at" in field_names:
            qs = qs.filter(deleted_at__isnull=True)
        return qs

    def _hold_row(self):
        """Make an edit wait for whoever is changing this record, then read it fresh.

        Saving writes every field. Without this, correcting a stock item's name while a sale goes
        through would put the old quantity back, and editing a batch could let it be posted twice.
        """
        rows = self.queryset.model._base_manager.filter(pk=self.kwargs.get(self.lookup_url_kwarg or self.lookup_field))
        if any(field.name == "restaurant" for field in rows.model._meta.fields):
            rows = rows.filter(restaurant=getattr(self.request, "restaurant", None))
        try:
            rows.select_for_update(no_key=True).first()
        except (BadValue, ValueError):
            pass  # not a real id; get_object answers with 404

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        self._hold_row()
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        self._hold_row()
        try:
            with transaction.atomic():
                return super().destroy(request, *args, **kwargs)
        except ProtectedError as exc:
            raise ValidationError({"detail": "This has other records linked to it, so it cannot be deleted"}) from exc

    def perform_create(self, serializer):
        kwargs = {}
        field_names = {f.name for f in serializer.Meta.model._meta.fields}
        if "restaurant" in field_names:
            kwargs["restaurant"] = self.request.restaurant
        if "created_by" in field_names:
            kwargs["created_by"] = self.request.user
        serializer.save(**kwargs)
