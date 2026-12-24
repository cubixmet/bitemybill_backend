from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.accounting.forms import MONEY_FIELDS, MoneyForm, period, read_form, read_request_id
from apps.common.audit import log_action
from apps.common.errors import friendly_errors
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet, reject_other_restaurants
from apps.customers.models import RestaurantCustomer
from apps.meal_plans import services
from apps.meal_plans.models import MealPause, MealPayment, MealPlan, MealPlanDish, MealSubscription
from apps.menu.models import MenuItem
from apps.orders.models import Order


def _may_approve(request):
    membership = getattr(request, "membership", None)
    return membership is None or membership.has_permission("customers", "Approve")


class DishSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="menu_item.name", read_only=True)
    quantity = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal("0.001"), default=1)

    class Meta:
        model = MealPlanDish
        fields = ("menu_item", "name", "quantity")


class MealPlanSerializer(serializers.ModelSerializer):
    dishes = DishSerializer(many=True, required=False)
    running = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = MealPlan
        fields = (
            "id", "name", "description", "period", "days", "basis", "price", "meals", "meals_per_day",
            "order_type", "is_active", "dishes", "running",
        )
        extra_kwargs = {
            "price": {"min_value": Decimal("1")},
            "meals": {"min_value": 1},
            "days": {"min_value": 1, "max_value": 730},
            "meals_per_day": {"min_value": 1, "max_value": 20},
        }

    def validate_dishes(self, rows):
        if len({row["menu_item"].pk for row in rows}) != len(rows):
            raise serializers.ValidationError("Add each dish once")
        return rows

    def validate(self, attrs):
        def value(name):
            return attrs.get(name, getattr(self.instance, name, None))

        if value("basis") != MealPlan.Basis.RUPEES and not value("meals"):
            raise serializers.ValidationError({"meals": "Enter how many meals the plan has"})
        if value("basis") == MealPlan.Basis.RUPEES:
            attrs["meals"] = None
        if value("period") == MealPlan.Period.CUSTOM and not value("days"):
            raise serializers.ValidationError({"days": "Enter how many days the plan lasts"})
        return attrs

    def _save_dishes(self, plan, rows):
        if rows is not None:
            plan.dishes.all().delete()
            MealPlanDish.objects.bulk_create(MealPlanDish(plan=plan, **row) for row in rows)
            getattr(plan, "_prefetched_objects_cache", {}).clear()

    @transaction.atomic
    def create(self, validated):
        rows = validated.pop("dishes", None)
        plan = super().create(validated)
        self._save_dishes(plan, rows)
        return plan

    @transaction.atomic
    def update(self, plan, validated):
        rows = validated.pop("dishes", None)
        plan = super().update(plan, validated)
        self._save_dishes(plan, rows)
        return plan


class MealPlanViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "customers"
    queryset = MealPlan.objects.prefetch_related("dishes__menu_item")
    serializer_class = MealPlanSerializer
    filterset_fields = ["is_active", "basis"]
    search_fields = ["name"]

    def get_queryset(self):
        return super().get_queryset().annotate(
            running=Count("subscriptions", filter=Q(subscriptions__closed_at__isnull=True))
        )

    def _manager_only(self):
        if not _may_approve(self.request):
            raise serializers.ValidationError({"detail": "Ask a manager to change the plans"})

    def perform_create(self, serializer):
        self._manager_only()
        super().perform_create(serializer)
        log_action(self.request, "meal_plan.created", serializer.instance, {"price": str(serializer.instance.price)})

    def perform_update(self, serializer):
        self._manager_only()
        serializer.save()
        log_action(self.request, "meal_plan.changed", serializer.instance, {"price": str(serializer.instance.price)})

    def perform_destroy(self, plan):
        """Customers may still hold it, so it is only taken off the list."""
        self._manager_only()
        plan.deleted_at = timezone.now()
        plan.save(update_fields=["deleted_at", "updated_at"])
        log_action(self.request, "meal_plan.deleted", plan)


class PauseSerializer(serializers.ModelSerializer):
    class Meta:
        model = MealPause
        fields = ("id", "start_on", "end_on", "days_added")


class PaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = MealPayment
        fields = (*MONEY_FIELDS, "kind")


class SubscriptionSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    customer_phone = serializers.CharField(source="customer.phone", read_only=True)
    status = serializers.CharField(read_only=True)
    balance = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    to_collect = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    meals_left = serializers.IntegerField(read_only=True)
    meals_today = serializers.IntegerField(read_only=True, default=0)
    pauses = PauseSerializer(many=True, read_only=True)
    dishes = DishSerializer(source="plan.dishes", many=True, read_only=True)
    renewed_as = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = MealSubscription
        fields = (
            "id", "customer", "customer_name", "customer_phone", "plan", "plan_name", "basis", "price", "meals",
            "meals_per_day", "order_type", "delivery_address", "note", "start_on", "end_on", "amount_paid",
            "amount_used", "amount_kept", "meals_used", "meals_left", "meals_today", "balance", "to_collect", "status",
            "pauses", "dishes", "renewed_from", "renewed_as", "closed_at", "closed_reason", "created_at",
        )
        # Money, meals and dates change only through the actions, except moving the end date.
        read_only_fields = tuple(
            f for f in fields if f not in ("order_type", "delivery_address", "note", "end_on", "meals_per_day")
        )

    def validate(self, attrs):
        sub = self.instance
        if sub.closed_at:
            raise serializers.ValidationError({"detail": "This subscription is closed"})
        if attrs.get("end_on", sub.end_on) < sub.start_on:
            raise serializers.ValidationError({"end_on": "The end date is before the start date"})
        order_type = attrs.get("order_type", sub.order_type)
        if order_type == Order.Type.DELIVERY and not attrs.get("delivery_address", sub.delivery_address).strip():
            raise serializers.ValidationError({"delivery_address": "Enter the delivery address"})
        return attrs


class TermsForm(serializers.Serializer):
    plan = serializers.PrimaryKeyRelatedField(queryset=MealPlan.objects.filter(deleted_at__isnull=True), required=False)
    price = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("1"), required=False, allow_null=True
    )
    start_on = serializers.DateField(required=False, allow_null=True)
    order_type = serializers.ChoiceField(choices=Order.Type.choices, required=False)
    delivery_address = serializers.CharField(required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True, max_length=255)
    payment = MoneyForm(required=False, allow_null=True)
    request_id = serializers.UUIDField(required=False, allow_null=True)


class StartForm(TermsForm):
    customer = serializers.PrimaryKeyRelatedField(queryset=RestaurantCustomer.objects.filter(deleted_at__isnull=True))
    plan = serializers.PrimaryKeyRelatedField(queryset=MealPlan.objects.filter(deleted_at__isnull=True))


class PauseForm(serializers.Serializer):
    start_on = serializers.DateField(required=False, allow_null=True)
    end_on = serializers.DateField(required=False, allow_null=True)


class CloseForm(serializers.Serializer):
    refund = MoneyForm(required=False, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255)


class ServeDish(serializers.Serializer):
    menu_item = serializers.PrimaryKeyRelatedField(queryset=MenuItem.objects.filter(deleted_at__isnull=True))
    quantity = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal("0.001"), default=1)


class ServeForm(serializers.Serializer):
    meals = serializers.IntegerField(min_value=1, max_value=50, default=1)
    dishes = ServeDish(many=True, required=False)
    extra = serializers.BooleanField(default=False)
    note = serializers.CharField(required=False, allow_blank=True, max_length=120)
    request_id = serializers.UUIDField(required=False, allow_null=True)


class SubscriptionViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "customers"
    permission_action = None
    queryset = MealSubscription.objects.select_related("customer", "plan", "renewed_as").prefetch_related(
        "pauses", "plan__dishes__menu_item"
    )
    serializer_class = SubscriptionSerializer
    filterset_fields = ["customer", "plan", "basis"]
    search_fields = ["customer__name", "customer__phone", "plan_name"]
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        rows = services.with_meals_today(super().get_queryset())
        shown = self.request.query_params.get("show")
        if shown == "open":
            rows = rows.filter(closed_at__isnull=True)
        elif shown == "closed":
            rows = rows.filter(closed_at__isnull=False)
        return rows

    def _read(self, form):
        data = read_form(form, self.request)
        reject_other_restaurants(data, self.request.restaurant)
        return data

    def _check_price(self, data, plan):
        if data.get("price") and data["price"] != plan.price and not _may_approve(self.request):
            raise serializers.ValidationError({"price": "Ask a manager to change the price"})

    def _answer(self, name, subscription, status=200, **payload):
        log_action(self.request, f"meal_subscription.{name}", subscription, payload)
        return Response(self.get_serializer(self.get_queryset().get(pk=subscription.pk)).data, status=status)

    def create(self, request, *args, **kwargs):
        data = self._read(StartForm)
        customer, plan = data.pop("customer"), data.pop("plan")
        self._check_price(data, plan)
        with friendly_errors():
            made = services.start(
                restaurant=request.restaurant, customer=customer, plan=plan, data=data, user=request.user
            )
        return self._answer("started", made, 201, plan=plan.name, price=str(made.price))

    def perform_update(self, serializer):
        before = serializer.instance.end_on
        serializer.save()
        log_action(
            self.request,
            "meal_subscription.changed",
            serializer.instance,
            {"end_on": [str(before), str(serializer.instance.end_on)]},
        )

    @action(detail=False, methods=["get"])
    def summary(self, request):
        return Response(services.summary(request.restaurant))

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        subscription = self.get_object()
        payments = PaymentSerializer(subscription.payments.all(), many=True).data
        dates = period(request.query_params) if request.query_params.get("from") else ()
        return Response({**services.history(subscription, *dates), "payments": payments})

    @action(detail=True, methods=["post"], permission_action="Edit")
    def renew(self, request, pk=None):
        subscription, data = self.get_object(), self._read(TermsForm)
        data.pop("plan", None)
        self._check_price(data, subscription.plan)
        with friendly_errors():
            made = services.renew(subscription, data, user=request.user)
        return self._answer("renewed", made, 201, previous=str(subscription.pk))

    @action(detail=True, methods=["post"], permission_scope="billing", permission_action="Create")
    def pay(self, request, pk=None):
        subscription = self.get_object()
        with friendly_errors():
            payment = services.receive(subscription, self._read(MoneyForm), user=request.user)
        return self._answer("paid", subscription, amount=str(payment.amount))

    @action(detail=True, methods=["post"], url_path="undo-payment", permission_scope="billing", permission_action="Refund")
    def undo_payment(self, request, pk=None):
        subscription = self.get_object()
        payment = next((p for p in subscription.payments.all() if str(p.pk) == str(request.data.get("payment"))), None)
        if payment is None:
            raise serializers.ValidationError({"detail": "Payment not found"})
        amount = payment.amount
        with friendly_errors():
            services.undo_payment(payment, user=request.user)
        return self._answer("payment_undone", subscription, amount=str(amount))

    @action(detail=True, methods=["post"], permission_action="Edit")
    def pause(self, request, pk=None):
        subscription, data = self.get_object(), self._read(PauseForm)
        with friendly_errors():
            services.pause(subscription, user=request.user, **data)
        return self._answer("paused", subscription, **{k: str(v) for k, v in data.items() if v})

    @action(detail=True, methods=["post"], permission_action="Edit")
    def resume(self, request, pk=None):
        subscription = self.get_object()
        with friendly_errors():
            services.resume(subscription)
        return self._answer("resumed", subscription)

    @action(detail=True, methods=["post"], permission_scope="billing", permission_action="Refund")
    def close(self, request, pk=None):
        subscription, data = self.get_object(), self._read(CloseForm)
        with friendly_errors():
            closed = services.close(
                subscription, refund=data.get("refund"), reason=data.get("reason") or "", user=request.user
            )
        return self._answer("closed", closed, kept=str(closed.amount_kept))

    @action(detail=True, methods=["post"], permission_scope="billing", permission_action="Refund")
    def reopen(self, request, pk=None):
        subscription = self.get_object()
        with friendly_errors():
            services.reopen(subscription, user=request.user)
        return self._answer("reopened", subscription)

    @action(detail=True, methods=["post"], permission_scope="orders", permission_action="Create")
    def serve(self, request, pk=None):
        subscription, data = self.get_object(), self._read(ServeForm)
        dishes = [{"menu_item": d["menu_item"].pk, "quantity": d["quantity"]} for d in data.pop("dishes", None) or []]
        with friendly_errors():
            order = services.serve(subscription, dishes=dishes, user=request.user, **data)
        answer = self._answer("served", subscription, order=order.number, meals=data["meals"])
        answer.data["order"] = {"id": str(order.pk), "number": order.number}
        return answer

    @action(detail=False, methods=["post"], url_path="serve-many", permission_scope="orders", permission_action="Create")
    def serve_many(self, request):
        """Body: {"subscriptions": [ids], "request_id"}. Serves one meal to each."""
        ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=200).run_validation(
            request.data.get("subscriptions")
        )
        found = self.get_queryset().filter(pk__in=ids)
        results = services.serve_many(found, request_id=read_request_id(request), user=request.user)
        served = [r["number"] for r in results if "number" in r]
        log_action(request, "meal_subscription.served_many", None, {"orders": served})
        return Response({"results": results, "served": len(served)})
