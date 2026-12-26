from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Prefetch
from rest_framework import mixins, permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.invite import send_set_password_email
from apps.billing.services import provision_restaurant
from apps.common.audit import changes_between, log_action, snapshot
from apps.common.permissions import HasRestaurantPermission
from apps.restaurants.models import Restaurant, RestaurantMembership, RestaurantSettings, Role
from apps.restaurants.roles import check_may_give, check_role_belongs, keep_an_owner
from apps.restaurants.serializers import (
    CatalogModuleSerializer,
    MembershipReadSerializer,
    MembershipWriteSerializer,
    RestaurantSerializer,
    SettingsSerializer,
)
from apps.billing.charging import note_days
from apps.billing.models import CatalogModule, RestaurantModule

User = get_user_model()


def _restaurant_queryset_for_serialize():
    return Restaurant.objects.select_related("settings").prefetch_related(
        "restaurants_taxslabs",
        Prefetch(
            "enabled_modules",
            queryset=RestaurantModule.objects.filter(enabled=True).select_related("module"),
        ),
        Prefetch(
            "memberships",
            queryset=RestaurantMembership.objects.filter(is_active=True)
            .select_related("role", "user")
            .prefetch_related("role__permissions"),
        ),
    )


class MyRestaurantsView(APIView):
    def get(self, request):
        restaurants = (
            _restaurant_queryset_for_serialize()
            .filter(memberships__user=request.user, memberships__is_active=True)
            .distinct()
        )
        return Response(RestaurantSerializer(restaurants, many=True, context={"request": request}).data)

    def post(self, request):
        name = request.data.get("name")
        if not name:
            return Response({"detail": "name required"}, status=400)
        restaurant = provision_restaurant(
            owner=request.user,
            name=name,
            restaurant_type=request.data.get("restaurant_type") or "",
            address=request.data.get("address") or "",
            owner_name=request.data.get("owner_name") or request.user.name,
            email=request.data.get("email") or request.user.email,
            phone=request.data.get("phone") or request.user.phone,
            modules=request.data.get("modules"),
        )
        log_action(request, "restaurant.created", restaurant)
        restaurant = _restaurant_queryset_for_serialize().filter(pk=restaurant.pk).first()
        return Response(RestaurantSerializer(restaurant, context={"request": request}).data, status=201)


def _log_settings(request, record, before):
    changes = changes_between(record, before, snapshot(record))
    if changes:
        log_action(request, "restaurant.settings_changed", record, {"changes": changes})


class RestaurantDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def _member_restaurant(self, request, pk):
        restaurant = _restaurant_queryset_for_serialize().filter(pk=pk).first()
        if not restaurant:
            return None, Response(status=404)
        if getattr(request.user, "user_kind", None) != "platform":
            # The restaurant in the address counts, not the one the person is working in.
            member = (
                RestaurantMembership.objects.filter(user=request.user, restaurant=restaurant, is_active=True)
                .select_related("role")
                .first()
            )
            if member is None:
                return None, Response(status=403)
            if request.method not in permissions.SAFE_METHODS and not member.has_permission("settings", "Edit"):
                self.permission_denied(request, message="Only people who can edit Settings can change these details")
        return restaurant, None

    def get(self, request, pk):
        restaurant, err = self._member_restaurant(request, pk)
        if err:
            return err
        return Response(RestaurantSerializer(restaurant, context={"request": request}).data)

    def patch(self, request, pk):
        restaurant, err = self._member_restaurant(request, pk)
        if err:
            return err
        ser = RestaurantSerializer(restaurant, data=request.data, partial=True, context={"request": request})
        ser.is_valid(raise_exception=True)
        before = snapshot(restaurant)
        ser.save()
        _log_settings(request, restaurant, before)
        restaurant = _restaurant_queryset_for_serialize().filter(pk=restaurant.pk).first()
        return Response(RestaurantSerializer(restaurant, context={"request": request}).data)


class RestaurantSettingsView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "settings"

    def get(self, request):
        settings_obj, _ = RestaurantSettings.objects.get_or_create(restaurant=request.restaurant)
        return Response(SettingsSerializer(settings_obj).data)

    def patch(self, request):
        settings_obj, _ = RestaurantSettings.objects.get_or_create(restaurant=request.restaurant)
        ser = SettingsSerializer(settings_obj, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        before = snapshot(settings_obj)
        ser.save()
        if "theme" in request.data:
            request.restaurant.theme = request.data["theme"]
            request.restaurant.save(update_fields=["theme"])
        _log_settings(request, settings_obj, before)
        return Response(SettingsSerializer(settings_obj).data)


class MembershipViewSet(viewsets.ModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "users"
    serializer_class = MembershipReadSerializer

    def get_queryset(self):
        if not getattr(self.request, "restaurant", None):
            return RestaurantMembership.objects.none()
        return RestaurantMembership.objects.filter(restaurant=self.request.restaurant).select_related(
            "user", "role"
        )

    def get_serializer_class(self):
        if self.action in ("create", "update", "partial_update"):
            return MembershipWriteSerializer
        return MembershipReadSerializer

    def _check_new_role(self, role):
        check_role_belongs(self.request.restaurant, role)
        check_may_give(self.request, role)

    def perform_create(self, serializer):
        self._check_new_role(serializer.validated_data["role"])
        serializer.save(restaurant=self.request.restaurant)
        log_action(self.request, "membership.created", serializer.instance, {"role": serializer.instance.role.name})

    def perform_update(self, serializer):
        member, wanted = serializer.instance, serializer.validated_data
        check_may_give(self.request, member.role)
        # A membership stays with its person. Someone else gets their own.
        wanted.pop("user", None)
        role = wanted.get("role", member.role)
        if role != member.role:
            self._check_new_role(role)
        if not role.is_owner or not wanted.get("is_active", True):
            keep_an_owner(member)
        before = snapshot(member)
        member = serializer.save()
        log_action(self.request, "membership.updated", member, {"changes": changes_between(member, before, snapshot(member))})

    @transaction.atomic
    def perform_destroy(self, instance):
        check_may_give(self.request, instance.role)
        keep_an_owner(instance)
        log_action(self.request, "membership.removed", instance)
        instance.delete()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        return Response(
            MembershipReadSerializer(serializer.instance).data,
            status=status.HTTP_201_CREATED,
        )

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(MembershipReadSerializer(serializer.instance).data)

    @action(detail=False, methods=["post"], url_path="invite")
    @transaction.atomic
    def invite(self, request):
        """Create (or reuse) a staff user, attach membership, and email invite link."""
        email = (request.data.get("email") or "").strip().lower()
        name = (request.data.get("name") or "").strip()
        phone = (request.data.get("phone") or "").strip()
        role_code = (request.data.get("role") or request.data.get("role_code") or "waiter").strip()
        if not email or "@" not in email:
            return Response({"email": "Valid email is required"}, status=400)
        if not name:
            return Response({"name": "Name is required"}, status=400)
        codes = (role_code, Role.starting_code(role_code, request.restaurant.pk))
        role = Role.available_to(request.restaurant).filter(code__in=codes).first()
        if not role:
            return Response({"role": "Choose one of this restaurant's roles"}, status=400)
        check_may_give(request, role)

        user = User.objects.filter(email__iexact=email).first()
        already = RestaurantMembership.objects.filter(user=user, restaurant=request.restaurant).first() if user else None
        if already:
            check_may_give(request, already.role)
            if not role.is_owner:
                keep_an_owner(already)
        created_user = False
        if not user:
            parts = name.split()
            user = User.objects.create_user(
                email=email,
                password=None,
                display_name=name,
                first_name=(parts[0] if parts else "")[:30],
                last_name=(" ".join(parts[1:]) if len(parts) > 1 else "")[:30],
                phone=phone,
                user_kind="staff",
            )
            user.set_unusable_password()
            user.save(update_fields=["password"])
            created_user = True
        else:
            updates = []
            if name and not (user.display_name or "").strip():
                user.display_name = name
                user.first_name = name.split(" ")[0][:30]
                updates.extend(["display_name", "first_name"])
            if phone and not user.phone:
                user.phone = phone
                updates.append("phone")
            if updates:
                user.save(update_fields=[*updates, "updated_at"])

        membership, created_mem = RestaurantMembership.objects.get_or_create(
            user=user,
            restaurant=request.restaurant,
            defaults={"role": role, "is_active": True},
        )
        if not created_mem:
            membership.role = role
            membership.is_active = True
            membership.save(update_fields=["role", "is_active", "updated_at"])

        invite_sent = False
        invite_error = ""
        try:
            send_set_password_email(user, restaurant_name=request.restaurant.name, invite=True)
            invite_sent = True
        except Exception as exc:  # noqa: BLE001 — keep membership even if mail fails
            invite_error = str(exc)

        log_action(
            request,
            "membership.invited",
            membership,
            {"email": email, "role": role.code, "created_user": created_user, "invite_sent": invite_sent},
        )
        data = MembershipReadSerializer(membership).data
        data["invite_sent"] = invite_sent
        data["created_user"] = created_user
        if invite_error:
            data["invite_error"] = invite_error
        return Response(data, status=201 if created_mem or created_user else 200)


class ModuleToggleView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "subscription"
    # GET uses View; mutating methods use Edit (toggle is not Create).
    permission_action = None

    def get_permissions(self):
        self.permission_action = "Edit" if self.request.method not in ("GET", "HEAD", "OPTIONS") else None
        return super().get_permissions()

    def get(self, request):
        enabled = list(
            RestaurantModule.objects.filter(restaurant=request.restaurant, enabled=True).values_list(
                "module__code", flat=True
            )
        )
        catalog = CatalogModuleSerializer(CatalogModule.objects.filter(is_active=True), many=True).data
        return Response({"enabled": enabled, "catalog": catalog})

    def post(self, request):
        codes = request.data.get("modules") or []
        # Before and after, so that a module counts for today if it was on at any moment.
        note_days(request.restaurant)
        RestaurantModule.objects.filter(restaurant=request.restaurant).update(enabled=False)
        for code in codes:
            mod = CatalogModule.objects.filter(code=code).first()
            if not mod:
                continue
            link, _ = RestaurantModule.objects.get_or_create(restaurant=request.restaurant, module=mod)
            link.enabled = True
            link.save(update_fields=["enabled"])
        note_days(request.restaurant)
        log_action(request, "modules.updated", request.restaurant, {"modules": codes})
        return self.get(request)
