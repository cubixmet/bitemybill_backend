"""A restaurant's own roles, and who may hand them out.

Owner is fixed and has full access. Only an owner makes or changes roles, and only an owner can
touch another owner. Everybody else can only hand out roles that can do no more than their own.
"""

from uuid import uuid4

from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import SAFE_METHODS

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantAccess
from apps.common.viewsets import TenantModelViewSet
from apps.restaurants.constants import PERMISSION_ACTIONS, PERMISSION_SCOPES
from apps.restaurants.models import Permission, Restaurant, RestaurantMembership, Role


def acts_as_owner(request) -> bool:
    if getattr(request.user, "user_kind", None) == "platform":
        return True
    member = getattr(request, "membership", None)
    return bool(member and member.role.is_owner)


def check_may_give(request, role):
    """Refuse a role this person may not hand out, or take away."""
    if acts_as_owner(request):
        return
    if role.is_owner:
        raise PermissionDenied("Only an owner can add, change or remove an owner")
    if role.grants() - request.membership.role.grants():
        raise PermissionDenied(f"{role.name} can do more than your own role. Ask an owner")


def check_role_belongs(restaurant, role):
    if not Role.available_to(restaurant).filter(pk=role.pk).exists():
        raise ValidationError({"role": "Choose one of this restaurant's roles"})


def keep_an_owner(member):
    """Call before taking the owner role from someone. The lock stops two owners leaving at once."""
    if not (member.role.is_owner and member.is_active):
        return
    Restaurant.objects.select_for_update().get(pk=member.restaurant_id)
    others = RestaurantMembership.objects.filter(
        restaurant_id=member.restaurant_id, role__code=Role.OWNER, is_active=True, user__is_active=True
    ).exclude(pk=member.pk)
    if not others.exists():
        raise ValidationError({"detail": "This is the only owner. Make someone else an owner first"})


class RoleSerializer(serializers.ModelSerializer):
    """Permissions are written and read as "menu:View"."""

    permissions = serializers.ListField(child=serializers.CharField(), required=False, write_only=True)
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    fixed = serializers.BooleanField(source="is_owner", read_only=True)
    users = serializers.SerializerMethodField()

    class Meta:
        model = Role
        fields = ("id", "code", "name", "description", "permissions", "fixed", "users")
        read_only_fields = ("code",)

    def get_users(self, role):
        counts = self.context.get("counts")
        if counts is not None:
            return counts.get(role.pk, 0)
        return role.memberships.filter(restaurant=self.context["request"].restaurant, is_active=True).count()

    def to_representation(self, role):
        grants = role.grants()
        return {
            **super().to_representation(role),
            "permissions": [f"{s}:{a}" for s in PERMISSION_SCOPES for a in PERMISSION_ACTIONS if (s, a) in grants],
        }

    def validate_name(self, name):
        others = Role.available_to(self.context["request"].restaurant).filter(name__iexact=name)
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise serializers.ValidationError("You already have a role with this name")
        return name

    def validate_permissions(self, values):
        pairs = {tuple(value.split(":", 1)) for value in values}
        for pair in pairs:
            if len(pair) != 2 or pair[0] not in PERMISSION_SCOPES or pair[1] not in PERMISSION_ACTIONS:
                raise serializers.ValidationError(f"{':'.join(pair)} is not a permission")
        # Nothing can be done on a page that cannot be opened.
        return pairs | {(scope, "View") for scope, _ in pairs}

    def _give(self, role, pairs):
        if pairs is not None:
            every = {(p.scope, p.action): p for p in Permission.objects.all()}
            role.permissions.set([every[pair] for pair in pairs if pair in every])

    @transaction.atomic
    def create(self, validated):
        pairs = validated.pop("permissions", None)
        role = Role.objects.create(**validated, code=f"role-{uuid4().hex[:12]}", is_system=False)
        self._give(role, pairs)
        return role

    @transaction.atomic
    def update(self, role, validated):
        pairs = validated.pop("permissions", None)
        role = super().update(role, validated)
        self._give(role, pairs)
        return role


class RolePermission(HasRestaurantAccess):
    message = "Only an owner can change roles"

    def has_permission(self, request, view):
        return super().has_permission(request, view) and (request.method in SAFE_METHODS or acts_as_owner(request))


class RoleViewSet(TenantModelViewSet):
    permission_classes = [RolePermission]
    queryset = Role.objects.prefetch_related("permissions")
    serializer_class = RoleSerializer
    filter_backends = []
    pagination_class = None

    def get_queryset(self):
        restaurant = getattr(self.request, "restaurant", None)
        if restaurant is None:
            return Role.objects.none()
        if self.request.method in SAFE_METHODS:
            roles = Role.available_to(restaurant).prefetch_related("permissions")
            return sorted(roles, key=lambda r: (not r.is_owner, r.name)) if self.action == "list" else roles
        # The owner role is not in this list, so it can be neither changed nor removed.
        return Role.objects.filter(restaurant=restaurant)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if self.action == "list" and getattr(self.request, "restaurant", None):
            counts = {}
            for role_id in RestaurantMembership.objects.filter(
                restaurant=self.request.restaurant, is_active=True
            ).values_list("role_id", flat=True):
                counts[role_id] = counts.get(role_id, 0) + 1
            context["counts"] = counts
        return context

    def perform_update(self, serializer):
        before = serializer.instance.grants()
        super().perform_update(serializer)
        role = Role.objects.prefetch_related("permissions").get(pk=serializer.instance.pk)
        serializer.instance = role
        added, removed = role.grants() - before, before - role.grants()
        if added or removed:
            log_action(
                self.request,
                "role.permissions_changed",
                role,
                {"added": sorted(":".join(p) for p in added), "removed": sorted(":".join(p) for p in removed)},
            )

    def perform_destroy(self, role):
        if used := role.memberships.count():
            raise ValidationError(
                {"detail": f"{used} {'person has' if used == 1 else 'people have'} this role. Give them another one first"}
            )
        super().perform_destroy(role)
