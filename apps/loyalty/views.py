from datetime import timedelta

from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.customers.models import RestaurantCustomer
from apps.loyalty.models import LoyaltyEarnRule, LoyaltyLedger, LoyaltyProgram, Reward, RewardRedemption
from apps.loyalty.services import options, redeem_reward
from apps.orders.models import Order


class ProgramSerializer(serializers.ModelSerializer):
    class Meta:
        model = LoyaltyProgram
        fields = ("id", "name", "points_per_amount", "amount_step", "is_active")


class RuleSerializer(serializers.ModelSerializer):
    target = serializers.SerializerMethodField()

    class Meta:
        model = LoyaltyEarnRule
        fields = ("id", "program", "kind", "label", "points", "multiplier", "menu_item", "category", "target", "is_active")
        extra_kwargs = {"points": {"min_value": 0}, "multiplier": {"min_value": 1}, "label": {"required": False}}

    def get_target(self, rule):
        found = rule.menu_item or rule.category
        return found.name if found else ""

    def validate(self, attrs):
        def now(name):
            return attrs.get(name, getattr(self.instance, name, None))

        Kind = LoyaltyEarnRule.Kind
        kind, target = now("kind"), None
        if kind in (Kind.MENU_ITEM, Kind.CATEGORY):
            field = "menu_item" if kind == Kind.MENU_ITEM else "category"
            target = now(field)
            if target is None:
                raise serializers.ValidationError({field: "Choose what earns the bonus"})
        if kind != Kind.CAMPAIGN and not now("points"):
            raise serializers.ValidationError({"points": "Enter how many points to give"})
        if not now("label"):
            attrs["label"] = target.name if target else Kind(kind).label
        return attrs


class RewardSerializer(serializers.ModelSerializer):
    menu_item_name = serializers.CharField(source="menu_item.name", read_only=True, default="")
    times_used = serializers.IntegerField(read_only=True, default=0)
    eligible_order_types = serializers.MultipleChoiceField(choices=Order.Type.choices, required=False)

    class Meta:
        model = Reward
        fields = (
            "id",
            "title",
            "kind",
            "points_cost",
            "min_order",
            "discount_kind",
            "discount_amount",
            "max_discount",
            "menu_item",
            "menu_item_name",
            "eligible_order_types",
            "usage_limit",
            "expires_at",
            "is_active",
            "times_used",
        )
        extra_kwargs = {name: {"min_value": 0} for name in ("points_cost", "min_order", "discount_amount", "max_discount")}

    def validate_eligible_order_types(self, value):
        return sorted(value)

    def validate(self, attrs):
        def now(name):
            return attrs.get(name, getattr(self.instance, name, None))

        if now("kind") == Reward.Kind.FREE_ITEM:
            if now("menu_item") is None:
                raise serializers.ValidationError({"menu_item": "Choose the free dish"})
        elif not now("discount_amount"):
            raise serializers.ValidationError({"discount_amount": "Enter the discount"})
        elif now("discount_kind") == Reward.DiscountKind.PERCENT and now("discount_amount") > 100:
            raise serializers.ValidationError({"discount_amount": "A percentage cannot be more than 100"})
        return attrs


class LedgerSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True)

    class Meta:
        model = LoyaltyLedger
        fields = ("id", "customer", "customer_name", "kind", "points", "balance_after", "reference", "note", "created_at")


class ProgramViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "loyalty"
    queryset = LoyaltyProgram.objects.all()
    serializer_class = ProgramSerializer


class RuleViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "loyalty"
    queryset = LoyaltyEarnRule.objects.select_related("menu_item", "category").order_by("created_at")
    serializer_class = RuleSerializer


class RewardViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "loyalty"
    queryset = (
        Reward.objects.select_related("menu_item")
        .annotate(times_used=Count("rewardredemption", filter=~Q(rewardredemption__status="returned")))
        .order_by("points_cost")
    )
    serializer_class = RewardSerializer
    ordering = ["points_cost"]

    def destroy(self, request, *args, **kwargs):
        if self.get_object().rewardredemption_set.exists():
            raise ValidationError({"detail": "Customers have used this reward. Turn it off instead."})
        return super().destroy(request, *args, **kwargs)


class LedgerViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "loyalty"
    queryset = LoyaltyLedger.objects.select_related("customer").order_by("-created_at")
    serializer_class = LedgerSerializer
    filterset_fields = ["customer", "kind"]
    http_method_names = ["get", "head", "options"]


class RedeemView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "loyalty"

    def post(self, request):
        customer = RestaurantCustomer.objects.filter(
            restaurant=request.restaurant, pk=request.data.get("customer")
        ).first()
        reward = Reward.objects.filter(restaurant=request.restaurant, pk=request.data.get("reward")).first()
        if not customer or not reward:
            return Response({"detail": "Invalid customer or reward"}, status=400)
        redemption = redeem_reward(customer=customer, reward=reward)
        log_action(request, "loyalty.redeemed", redemption)
        return Response({"id": str(redemption.id), "points_spent": redemption.points_spent}, status=201)


class OptionsView(APIView):
    """The rewards one customer can use now, for the till."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "orders"

    def get(self, request):
        customer = get_object_or_404(
            RestaurantCustomer, pk=request.query_params.get("customer"), restaurant=request.restaurant
        )
        return Response({"points_balance": customer.points_balance, "rewards": options(customer)})


class SummaryView(APIView):
    """Points given and used in the last 30 days, and what customers still hold."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "loyalty"

    def get(self, request):
        Kind = LoyaltyLedger.Kind
        since = timezone.now() - timedelta(days=30)
        entries = LoyaltyLedger.objects.filter(restaurant=request.restaurant, created_at__gte=since)
        moved = entries.aggregate(
            earned=Sum("points", filter=Q(kind=Kind.EARNED)), spent=Sum("points", filter=Q(kind=Kind.REDEEMED))
        )
        used = RewardRedemption.objects.filter(
            restaurant=request.restaurant, status=RewardRedemption.Status.APPLIED, updated_at__gte=since
        ).aggregate(n=Count("id"), amount=Sum("amount"))
        held = RestaurantCustomer.objects.filter(restaurant=request.restaurant, points_balance__gt=0).aggregate(
            n=Count("id"), points=Sum("points_balance")
        )
        return Response(
            {
                "earned": moved["earned"] or 0,
                "redeemed": -(moved["spent"] or 0),
                "rewards_used": used["n"],
                "discount_given": used["amount"] or 0,
                "points_held": held["points"] or 0,
                "customers_with_points": held["n"],
            }
        )
