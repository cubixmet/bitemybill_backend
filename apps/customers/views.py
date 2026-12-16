from django.db.models import Count, DecimalField, Max, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.accounting.forms import MONEY_FIELDS, MoneyForm, period, read_form
from apps.common.audit import log_action
from apps.common.errors import friendly_errors
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.customers.credit import (
    credit_report,
    customer_statement,
    issue_statement,
    outstanding,
    receive_money,
    statement_status,
    undo_receipt,
    with_outstanding,
)
from apps.customers.models import CustomerAddress, CustomerMessage, CustomerReceipt, CustomerStatement, RestaurantCustomer
from apps.orders.models import Order


class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerAddress
        fields = ("id", "label", "line", "landmark", "is_default")


class CustomerSerializer(serializers.ModelSerializer):
    addresses = AddressSerializer(many=True, read_only=True)
    is_app_user = serializers.SerializerMethodField()
    orders_count = serializers.IntegerField(read_only=True, required=False)
    spend_total = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, required=False)
    last_order_at = serializers.DateTimeField(read_only=True, required=False, allow_null=True)
    delivery_completed_count = serializers.IntegerField(read_only=True, required=False)
    segment_flags = serializers.SerializerMethodField()
    outstanding = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, required=False)

    class Meta:
        model = RestaurantCustomer
        fields = (
            "id",
            "user",
            "name",
            "phone",
            "email",
            "status",
            "source",
            "enquiry_note",
            "enquiry_at",
            "notes",
            "points_balance",
            "addresses",
            "is_app_user",
            "orders_count",
            "spend_total",
            "last_order_at",
            "delivery_completed_count",
            "segment_flags",
            "created_at",
            "credit_enabled",
            "credit_blocked",
            "credit_limit",
            "monthly_statement",
            "credit_days",
            "outstanding",
        )
        read_only_fields = ("points_balance", "enquiry_at", "credit_blocked")
        extra_kwargs = {"credit_limit": {"min_value": 0}, "credit_days": {"max_value": 365}}

    def validate(self, attrs):
        """Letting someone pay later is a manager's decision."""
        terms = {"credit_enabled", "credit_limit"} & set(attrs)
        changed = [f for f in terms if attrs[f] != (getattr(self.instance, f) if self.instance else None or False)]
        membership = getattr(self.context.get("request"), "membership", None)
        if changed and membership and not membership.has_permission("customers", "Approve"):
            raise serializers.ValidationError({"detail": "Ask a manager to change this customer's credit"})
        return attrs

    def _keep_decision(self, validated, before):
        """Switching credit off is remembered, so a cashier cannot switch it on by giving credit."""
        if "credit_enabled" in validated and validated["credit_enabled"] != before:
            validated["credit_blocked"] = not validated["credit_enabled"]

    def get_is_app_user(self, obj):
        return bool(obj.user_id) or obj.source == RestaurantCustomer.Source.APP

    def get_segment_flags(self, obj):
        delivery_done = (
            obj.source == RestaurantCustomer.Source.DELIVERY
            or int(getattr(obj, "delivery_completed_count", 0) or 0) > 0
        )
        return {
            "enquiry": obj.source == RestaurantCustomer.Source.ENQUIRY,
            "app_user": self.get_is_app_user(obj),
            "delivery_done": delivery_done,
        }

    def create(self, validated):
        if validated.get("source") == RestaurantCustomer.Source.ENQUIRY and not validated.get("enquiry_at"):
            validated["enquiry_at"] = timezone.now()
        return super().create(validated)

    def update(self, instance, validated):
        self._keep_decision(validated, instance.credit_enabled)
        if (
            validated.get("source") == RestaurantCustomer.Source.ENQUIRY
            and instance.source != RestaurantCustomer.Source.ENQUIRY
            and not validated.get("enquiry_at")
            and not instance.enquiry_at
        ):
            validated["enquiry_at"] = timezone.now()
        return super().update(instance, validated)


class ReceiptSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerReceipt
        fields = (*MONEY_FIELDS, "customer")


class StatementSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True)

    class Meta:
        model = CustomerStatement
        fields = (
            "id", "customer", "customer_name", "period_start", "period_end", "opening", "billed", "received", "closing", "due_on"
        )

    def to_representation(self, obj):
        return {**super().to_representation(obj), **statement_status(obj)}


class CustomerMessageSerializer(serializers.ModelSerializer):
    answered = serializers.BooleanField(write_only=True)
    answered_by_name = serializers.CharField(source="answered_by.name", read_only=True, default="")

    class Meta:
        model = CustomerMessage
        fields = ("id", "name", "phone", "email", "text", "created_at", "answered", "answered_at", "answered_by_name")
        read_only_fields = ("name", "phone", "email", "text", "answered_at")

    def update(self, message, validated):
        if "answered" in validated and validated["answered"] != bool(message.answered_at):
            done = validated["answered"]
            message.answered_at = timezone.now() if done else None
            message.answered_by = self.context["request"].user if done else None
            message.save(update_fields=["answered_at", "answered_by", "updated_at"])
        return message


class CustomerMessageViewSet(TenantModelViewSet):
    """What guests wrote on the Contact page. Staff mark a message answered, and never change its words."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "customers"
    http_method_names = ["get", "patch", "delete", "head", "options"]
    queryset = CustomerMessage.objects.select_related("answered_by")
    serializer_class = CustomerMessageSerializer


class CustomerViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "customers"
    permission_action = None
    queryset = RestaurantCustomer.objects.prefetch_related("addresses")
    serializer_class = CustomerSerializer
    search_fields = ["name", "phone", "email", "enquiry_note"]

    def get_queryset(self):
        qs = (
            super()
            .get_queryset()
            .annotate(
                orders_count=Count("orders", distinct=True),
                spend_total=Coalesce(
                    Sum(
                        "orders__total",
                        filter=~Q(orders__status=Order.Status.CANCELLED),
                    ),
                    Value(0),
                    output_field=DecimalField(max_digits=14, decimal_places=2),
                ),
                last_order_at=Max("orders__created_at"),
                delivery_completed_count=Count(
                    "orders",
                    filter=Q(
                        orders__order_type=Order.Type.DELIVERY,
                        orders__status=Order.Status.COMPLETED,
                    )
                    | Q(orders__delivery_job__status="delivered"),
                    distinct=True,
                ),
            )
        )
        qs = with_outstanding(qs)
        segment = (self.request.query_params.get("segment") or "").strip().lower()
        source = (self.request.query_params.get("source") or "").strip().lower()
        if source:
            qs = qs.filter(source=source)
        if segment == "enquiries":
            qs = qs.filter(source=RestaurantCustomer.Source.ENQUIRY)
        elif segment == "credit":
            qs = qs.filter(Q(credit_enabled=True) | Q(outstanding__gt=0))
        elif segment == "app_users":
            qs = qs.filter(Q(user__isnull=False) | Q(source=RestaurantCustomer.Source.APP))
        elif segment == "delivery_done":
            qs = qs.filter(
                Q(source=RestaurantCustomer.Source.DELIVERY)
                | Q(orders__order_type=Order.Type.DELIVERY, orders__status=Order.Status.COMPLETED)
                | Q(orders__delivery_job__status="delivered")
            ).distinct()
        return qs

    def perform_destroy(self, instance):
        if outstanding(instance):
            raise serializers.ValidationError({"detail": f"{instance.name} still owes money, so they cannot be deleted"})
        instance.delete()

    @action(detail=False, methods=["get"], url_path="credit-report")
    def credit_report(self, request):
        return Response(credit_report(request.restaurant))

    @action(detail=True, methods=["get"])
    def statement(self, request, pk=None):
        customer = self.get_object()
        issued = StatementSerializer(customer.statements.select_related("customer"), many=True).data
        return Response({**customer_statement(customer, *period(request.query_params, days=90)), "issued": issued})

    @action(detail=True, methods=["post"], url_path="issue-statement")
    def issue_statement(self, request, pk=None):
        """Body: {"month": "YYYY-MM"}"""
        try:
            start = timezone.datetime.strptime(str(request.data.get("month")), "%Y-%m").date()
        except ValueError as exc:
            raise serializers.ValidationError({"month": "Choose a month"}) from exc
        with friendly_errors():
            issued = issue_statement(self.get_object(), start)
        return Response(StatementSerializer(issued).data, status=201)

    @action(detail=True, methods=["post"], permission_scope="billing", permission_action="Create")
    def receive(self, request, pk=None):
        """Money from a customer against what they owe. The oldest bills are settled first."""
        customer = self.get_object()
        with friendly_errors():
            receipt = receive_money(customer, read_form(MoneyForm, request), user=request.user)
        log_action(request, "customer.paid", customer, {"amount": str(receipt.amount)})
        return Response({**ReceiptSerializer(receipt).data, "outstanding": outstanding(customer)}, status=201)

    @action(detail=True, methods=["post"], url_path="undo-receipt", permission_scope="billing", permission_action="Refund")
    def undo_receipt(self, request, pk=None):
        customer = self.get_object()
        receipt = next((r for r in customer.receipts.all() if str(r.pk) == str(request.data.get("receipt"))), None)
        if receipt is None:
            raise serializers.ValidationError({"detail": "Payment not found"})
        amount = receipt.amount
        with friendly_errors():
            undo_receipt(receipt, user=request.user)
        log_action(request, "customer.payment_undone", customer, {"amount": str(amount)})
        return Response({"outstanding": outstanding(customer)})

    @action(detail=False, methods=["get"])
    def summary(self, request):
        base = RestaurantCustomer.objects.filter(restaurant=request.restaurant, deleted_at__isnull=True)
        data = {
            "total": base.count(),
            "enquiries": base.filter(source=RestaurantCustomer.Source.ENQUIRY).count(),
            "app_users": base.filter(Q(user__isnull=False) | Q(source=RestaurantCustomer.Source.APP)).count(),
            "delivery_done": base.filter(
                Q(source=RestaurantCustomer.Source.DELIVERY)
                | Q(orders__order_type=Order.Type.DELIVERY, orders__status=Order.Status.COMPLETED)
                | Q(orders__delivery_job__status="delivered")
            )
            .distinct()
            .count(),
            "points_outstanding": base.aggregate(
                s=Coalesce(Sum("points_balance"), Value(0), output_field=DecimalField(max_digits=14, decimal_places=2))
            )["s"],
        }
        return Response(data)
