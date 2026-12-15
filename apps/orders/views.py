from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet, reject_other_restaurants
from apps.accounting.models import Account
from apps.meal_plans.models import MealSubscription
from apps.orders.models import (
    DiningTable,
    KitchenTicket,
    Order,
    OrderItem,
    OrderItemModifier,
    OrderPayment,
    TableSession,
)
from apps.orders.services import (
    advance_ticket,
    cancel_order,
    change_status,
    collect_payment,
    create_order,
    refund_order,
    send_kot,
)


class TableSerializer(serializers.ModelSerializer):
    class Meta:
        model = DiningTable
        fields = ("id", "code", "zone", "seats", "status", "join_code")


class SessionSerializer(serializers.ModelSerializer):
    table_code = serializers.CharField(source="table.code", read_only=True)

    class Meta:
        model = TableSession
        fields = (
            "id",
            "table",
            "table_code",
            "customer",
            "guest_count",
            "status",
            "opened_at",
            "closed_at",
        )


class ModifierInSerializer(serializers.Serializer):
    name = serializers.CharField()
    price = serializers.DecimalField(max_digits=12, decimal_places=2)


class OrderItemInSerializer(serializers.Serializer):
    menu_item = serializers.UUIDField(required=False)
    name = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit_price = serializers.DecimalField(max_digits=12, decimal_places=2)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=255)
    station = serializers.CharField(required=False, allow_blank=True)
    modifiers = ModifierInSerializer(many=True, required=False)


class OrderWriteSerializer(serializers.Serializer):
    order_type = serializers.ChoiceField(choices=Order.Type.choices)
    channel = serializers.ChoiceField(choices=Order.Channel.choices, required=False)
    session = serializers.UUIDField(required=False)
    table = serializers.UUIDField(required=False)
    customer = serializers.UUIDField(required=False)
    customer_name = serializers.CharField(required=False, allow_blank=True)
    customer_phone = serializers.CharField(required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=255)
    discount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    delivery_fee = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    packaging_fee = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    payment_mode = serializers.CharField(required=False, allow_blank=True)
    delivery_address = serializers.CharField(required=False, allow_blank=True)
    request_id = serializers.UUIDField(required=False, allow_null=True)
    # A loyalty reward. The server works out what it takes off.
    reward = serializers.UUIDField(required=False, allow_null=True)
    items = OrderItemInSerializer(many=True)


class OrderItemOutSerializer(serializers.ModelSerializer):
    modifiers = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = ("id", "menu_item", "name", "quantity", "unit_price", "notes", "station", "kitchen_status", "components", "modifiers", "tax_rate", "hsn_code")

    def get_modifiers(self, obj):
        return [{"name": m.name, "price": m.price} for m in obj.modifiers.all()]


class OrderPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderPayment
        fields = ("id", "kind", "method", "amount", "paid_on", "reference", "note", "created_at")


class PaymentLineSerializer(serializers.Serializer):
    method = serializers.CharField(required=False, allow_blank=True, max_length=40)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    reference = serializers.CharField(required=False, allow_blank=True, max_length=80)
    account = serializers.PrimaryKeyRelatedField(queryset=Account.objects.all(), required=False, allow_null=True)
    # Pays this part from food the customer bought ahead.
    subscription = serializers.PrimaryKeyRelatedField(
        queryset=MealSubscription.objects.all(), required=False, allow_null=True
    )


class CollectSerializer(serializers.Serializer):
    """`payments` splits the bill. With only `payment_mode`, the whole balance is paid that way."""

    payment_mode = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=40)
    payments = PaymentLineSerializer(many=True, required=False)
    # The rest goes on the customer's account, to be paid later.
    on_credit = serializers.BooleanField(required=False, default=False)
    customer = serializers.UUIDField(required=False, allow_null=True)
    request_id = serializers.UUIDField(required=False, allow_null=True)


class RefundSerializer(serializers.Serializer):
    method = serializers.CharField(required=False, allow_blank=True, max_length=40)
    refunds = PaymentLineSerializer(many=True, required=False)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255)
    request_id = serializers.UUIDField(required=False, allow_null=True)


def _read(serializer_class, request):
    ser = serializer_class(data=request.data)
    ser.is_valid(raise_exception=True)
    return ser.validated_data


class OrderSerializer(serializers.ModelSerializer):
    items = OrderItemOutSerializer(many=True, read_only=True)
    payments = OrderPaymentSerializer(many=True, read_only=True)
    balance = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    refund_due = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    table_code = serializers.CharField(source="table.code", read_only=True, default="")

    class Meta:
        model = Order
        fields = (
            "id",
            "number",
            "order_type",
            "channel",
            "status",
            "payment_status",
            "session",
            "table",
            "table_code",
            "customer",
            "customer_name",
            "customer_phone",
            "delivery_address",
            "notes",
            "subtotal",
            "discount",
            "tax",
            "tax_lines",
            "tax_inclusive",
            "delivery_fee",
            "packaging_fee",
            "total",
            "payment_mode",
            "amount_paid",
            "returned_amount",
            "balance",
            "refund_due",
            "on_credit",
            "payments",
            "placed_at",
            "items",
        )


class KitchenTicketSerializer(serializers.ModelSerializer):
    number = serializers.CharField(source="order.number", read_only=True)
    order_type = serializers.CharField(source="order.order_type", read_only=True)
    table_code = serializers.CharField(source="order.table.code", read_only=True, default="")
    customer_name = serializers.CharField(source="order.customer_name", read_only=True)
    lines = serializers.SerializerMethodField()

    class Meta:
        model = KitchenTicket
        fields = (
            "id",
            "order",
            "number",
            "order_type",
            "table_code",
            "customer_name",
            "stage",
            "priority",
            "sla_minutes",
            "note",
            "created_at",
            "updated_at",
            "lines",
        )

    def get_lines(self, obj):
        return [
            {
                "id": str(l.id),
                "name": l.name,
                "qty": l.quantity,
                "station": l.station,
                "instructions": l.instructions,
                "stage": l.stage,
            }
            for l in obj.lines.all()
        ]


class TableViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "tables"
    queryset = DiningTable.objects.all()
    serializer_class = TableSerializer
    search_fields = ["code", "zone"]

    def perform_update(self, serializer):
        super().perform_update(serializer)
        # The guests have left, so the next ones start a visit of their own.
        if serializer.validated_data.get("status") == DiningTable.Status.FREE:
            TableSession.objects.filter(table=serializer.instance).exclude(status=TableSession.Status.CLOSED).update(
                status=TableSession.Status.CLOSED, closed_at=timezone.now()
            )


class SessionViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "tables"
    queryset = TableSession.objects.select_related("table")
    serializer_class = SessionSerializer


class OrderViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "orders"
    permission_action = None
    queryset = Order.objects.prefetch_related("items__modifiers", "payments").select_related("table")
    serializer_class = OrderSerializer
    filterset_fields = ["order_type", "status", "payment_status", "channel", "customer"]
    search_fields = ["number", "customer_name", "customer_phone"]
    # An order changes only through its actions, so totals and payments cannot be typed over.
    http_method_names = ["get", "post", "head", "options"]

    def create(self, request, *args, **kwargs):
        ser = OrderWriteSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        order = create_order(restaurant=request.restaurant, user=request.user, data=ser.validated_data)
        log_action(request, "order.created", order, {"number": order.number})
        return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def send_kot(self, request, pk=None):
        order = self.get_object()
        ticket = send_kot(order, request.user)
        return Response(KitchenTicketSerializer(ticket).data)

    @action(detail=True, methods=["post"])
    def collect_payment(self, request, pk=None):
        data = _read(CollectSerializer, request)
        reject_other_restaurants(data, request.restaurant)
        order = collect_payment(
            self.get_object(),
            data.get("payment_mode") or "",
            request.user,
            payments=data.get("payments"),
            request_id=data.get("request_id"),
            on_credit=data["on_credit"],
            customer=data.get("customer"),
        )
        log_action(request, "order.payment", order, {"paid": str(order.amount_paid), "mode": order.payment_mode})
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"], permission_scope="billing", permission_action="Refund")
    def refund(self, request, pk=None):
        data = _read(RefundSerializer, request)
        before = (order := self.get_object()).amount_paid
        order = refund_order(
            order,
            refunds=data.get("refunds"),
            method=data.get("method") or "",
            reason=data.get("reason") or "",
            user=request.user,
            request_id=data.get("request_id"),
        )
        log_action(request, "order.refunded", order, {"amount": str(before - order.amount_paid), "reason": data.get("reason") or ""})
        return Response(OrderSerializer(order).data)

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        order = self.get_object()
        status_value = request.data.get("status")
        if status_value not in dict(Order.Status.choices):
            return Response({"detail": "Invalid status"}, status=400)
        if status_value == Order.Status.CANCELLED and order.status != Order.Status.CANCELLED:
            return self.cancel(request, pk=pk)
        return Response(OrderSerializer(change_status(order, status_value, request.user)).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        order = cancel_order(self.get_object(), user=request.user)
        log_action(request, "order.cancelled", order)
        return Response(OrderSerializer(order).data)


class KitchenViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "kitchen"
    queryset = KitchenTicket.objects.select_related("order__table").prefetch_related("lines")
    serializer_class = KitchenTicketSerializer
    http_method_names = ["get", "patch", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action == "list":
            qs = qs.exclude(order__status=Order.Status.CANCELLED)
        return qs

    def partial_update(self, request, *args, **kwargs):
        ticket = self.get_object()
        stage = request.data.get("stage")
        if stage:
            advance_ticket(ticket, stage)
        return Response(KitchenTicketSerializer(ticket).data)
