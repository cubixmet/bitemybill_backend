import re
from decimal import Decimal

from rest_framework import serializers

from apps.billing.models import CatalogModule, RestaurantModule
from apps.restaurants.models import Restaurant, RestaurantMembership, RestaurantSettings, Role


def clean_gstin(value):
    value = value.strip().upper()
    if value and not re.fullmatch(r"[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]", value):
        raise serializers.ValidationError("A GSTIN has 15 characters, like 32ABCDE1234F1Z5")
    return value


class SettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = RestaurantSettings
        exclude = ("id", "restaurant", "created_at", "updated_at")
        # The books are started from Accounting, with the counted balances.
        read_only_fields = ("books_started_at",)
        extra_kwargs = {
            name: {"min_value": Decimal("0"), "max_value": Decimal("100")}
            for name in ("tax_rate", "target_food_cost_pct", "min_margin_pct", "cost_rise_alert_pct", "waste_alert_pct")
        } | {
            "half_day_under_hours": {"min_value": Decimal("0"), "max_value": Decimal("24")},
            "month_working_days": {"min_value": 1, "max_value": 31},
        }

    def validate_gstin(self, value):
        return clean_gstin(value)


class RestaurantSerializer(serializers.ModelSerializer):
    settings = SettingsSerializer(read_only=True)
    modules = serializers.SerializerMethodField()
    role = serializers.SerializerMethodField()
    # The GST rates a dish can have. They are managed at current/gst-slabs/.
    tax_slabs = serializers.SerializerMethodField()
    role_name = serializers.SerializerMethodField()
    # What the signed-in person may do here, as "menu:View".
    permissions = serializers.SerializerMethodField()
    pwa_url = serializers.CharField(read_only=True)
    pwa_host = serializers.CharField(read_only=True)

    class Meta:
        model = Restaurant
        fields = (
            "id",
            "name",
            "slug",
            "owner_name",
            "email",
            "phone",
            "restaurant_type",
            "address",
            "city",
            "branch",
            "location",
            "initials",
            "currency",
            "timezone",
            "order_prefix",
            "theme",
            "description",
            "custom_domain",
            "custom_domain_status",
            "pwa_url",
            "pwa_host",
            "account_status",
            "grace_months_used",
            "outstanding_amount",
            "is_archived",
            "settings",
            "modules",
            "role",
            "role_name",
            "permissions",
            "tax_slabs",
        )
        read_only_fields = (
            "account_status",
            "grace_months_used",
            "outstanding_amount",
            "slug",
            # The web address has its own screen, which checks it. Archiving is for the platform.
            "custom_domain",
            "custom_domain_status",
            "is_archived",
            "pwa_url",
            "pwa_host",
        )

    def get_tax_slabs(self, obj):
        return [{"id": str(slab.pk), "name": slab.name, "rate": str(slab.rate)} for slab in obj.restaurants_taxslabs.all()]

    def get_modules(self, obj):
        cache = getattr(obj, "_prefetched_objects_cache", None)
        if cache is not None and "enabled_modules" in cache:
            return [
                link.module.code
                for link in obj.enabled_modules.all()
                if link.enabled and getattr(link, "module", None) is not None
            ]
        return list(
            RestaurantModule.objects.filter(restaurant=obj, enabled=True).values_list("module__code", flat=True)
        )

    def _my_role(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return None
        cache = getattr(obj, "_prefetched_objects_cache", None)
        if cache is not None and "memberships" in cache:
            return next((m.role for m in obj.memberships.all() if m.user_id == request.user.id and m.is_active), None)
        member = obj.memberships.filter(user=request.user, is_active=True).select_related("role").first()
        return member.role if member else None

    def get_role(self, obj):
        role = self._my_role(obj)
        return role.code if role else None

    def get_role_name(self, obj):
        role = self._my_role(obj)
        return role.name if role else ""

    def get_permissions(self, obj):
        role = self._my_role(obj)
        return sorted(f"{scope}:{action}" for scope, action in role.grants()) if role else []


class MembershipWriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = RestaurantMembership
        fields = ("id", "user", "role", "is_active")


class MembershipReadSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source="user.email")
    name = serializers.CharField(source="user.name")
    phone = serializers.CharField(source="user.phone")
    role_code = serializers.CharField(source="role.code")
    role_name = serializers.CharField(source="role.name")
    has_usable_password = serializers.SerializerMethodField()

    class Meta:
        model = RestaurantMembership
        fields = (
            "id",
            "user",
            "email",
            "name",
            "phone",
            "role",
            "role_code",
            "role_name",
            "is_active",
            "has_usable_password",
            "created_at",
            "updated_at",
        )

    def get_has_usable_password(self, obj):
        return bool(obj.user.has_usable_password())


class CatalogModuleSerializer(serializers.ModelSerializer):
    class Meta:
        model = CatalogModule
        fields = ("id", "code", "name", "group", "description", "monthly_price", "is_active", "aliases")
