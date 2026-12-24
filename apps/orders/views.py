from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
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
    KitchenTicketItem,
    Order,
    OrderEdit,
    OrderItem,
    OrderItemModifier,
    OrderPayment,
    TableSession,
)
from apps.orders.editing import edit_bill
from apps.orders.services import (
    advance_ticket,
    cancel_order,
    change_status,
    collect_payment,
    create_order,
    mark_dish,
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
    """A size or an add-on, by id or by name. Its price comes from the menu."""

    option = serializers.UUIDField(required=False)
    name = serializers.CharField(required=False)
    price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)


class OrderItemInSerializer(serializers.Serializer):
    menu_item = serializers.UUIDField(required=False)
    name = serializers.CharField()
    quantity = serializers.DecimalField(max_digits=10, decimal_places=3, default=1)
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
        fields = ("id", "menu_item", "name", "variant", "quantity", "unit_price", "notes", "station", "kitchen_status", "components", "modifiers", "tax_rate", "hsn_code")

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
    # Instead of `customer`: the person with this phone number, added if they are new.
    customer_name = serializers.CharField(required=False, allow_blank=True, max_length=120)
    customer_phone = serializers.CharField(required=False, allow_blank=True, max_length=20)
    # Rupees off, given while paying.
    discount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    request_id = serializers.UUIDField(required=False, allow_null=True)


class RefundSerializer(serializers.Serializer):
    method = serializers.CharField(required=False, allow_blank=True, max_length=40)
    refunds = PaymentLineSerializer(many=True, required=False)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=255)
    request_id = serializers.UUIDField(required=False, allow_null=True)


class EditLineSerializer(serializers.Serializer):
    """A line already on the bill has an `id`. A new one has a `menu_item`."""

    id = serializers.UUIDField(required=False)
    menu_item = serializers.UUIDField(required=False)
    quantity = serializers.DecimalField(max_digits=10, decimal_places=3)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=255)
    modifiers = ModifierInSerializer(many=True, required=False)


class EditBillSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=255, error_messages={"blank": "Say why the bill is being changed"})
    # The whole bill as it should be. A line left out comes off.
    items = EditLineSerializer(many=True, required=False)
    discount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    delivery_fee = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    packaging_fee = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    customer_name = serializers.CharField(required=False, allow_blank=True, max_length=120)
    customer_phone = serializers.CharField(required=False, allow_blank=True, max_length=20)
    wasted = serializers.BooleanField(required=False, default=False)
    to_kitchen = serializers.BooleanField(required=False, default=True)
    was_total = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    request_id = serializers.UUIDField(required=False, allow_null=True)


class OrderEditSerializer(serializers.ModelSerializer):
    by = serializers.CharField(source="created_by.name", read_only=True, default="")

    class Meta:
        model = OrderEdit
        fields = ("id", "kind", "reason", "changes", "before", "after", "total_before", "total_after", "by", "created_at")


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


class StaffItemSerializer(OrderItemOutSerializer):
    """Staff also see each dish's part of the discount. Guests and the printed bill do not."""

    class Meta(OrderItemOutSerializer.Meta):
        fields = (*OrderItemOutSerializer.Meta.fields, "discount")


class StaffOrderSerializer(OrderSerializer):
    items = StaffItemSerializer(many=True, read_only=True)
    edits = OrderEditSerializer(many=True, read_only=True)
    # The part of the discount that a loyalty reward gave.
    reward_discount = serializers.SerializerMethodField()

    class Meta(OrderSerializer.Meta):
        fields = (*OrderSerializer.Meta.fields, "edits", "reward_discount", "completed_at", "locked", "locks_at")

    def get_reward_discount(self, obj):
        return sum((r.amount for r in obj.rewardredemption_set.all() if r.status == r.Status.APPLIED), Decimal("0"))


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
        done = obj.stage in (KitchenTicket.Stage.READY, KitchenTicket.Stage.COMPLETED)
        return [
            {
                "id": str(l.id),
                "name": l.name,
                "qty": l.quantity,
                "station": l.station,
                "instructions": l.instructions,
                "stage": KitchenTicketItem.Stage.READY if done else l.stage,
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


def _dish(line) -> str:
    return f"{line.quantity.normalize():f} × {line.name}"


class OrderViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "orders"
    quiet = True  # each action below writes its own entry
    permission_action = None
    queryset = Order.objects.prefetch_related(
        "items__modifiers", "payments", "edits__created_by", "rewardredemption_set"
    ).select_related("table")
    serializer_class = StaffOrderSerializer
    filterset_fields = ["order_type", "status", "payment_status", "channel", "customer"]
    search_fields = ["number", "customer_name", "customer_phone"]
    # An order changes only through its actions, so totals and payments cannot be typed over.
    http_method_names = ["get", "post", "head", "options"]

    def create(self, request, *args, **kwargs):
        ser = OrderWriteSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        order = create_order(restaurant=request.restaurant, user=request.user, data=ser.validated_data)
        log_action(
            request,
            "order.created",
            order,
            {"total": order.total, "discount": order.discount, "dishes": [_dish(line) for line in order.items.all()]},
        )
        return Response(StaffOrderSerializer(order).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def send_kot(self, request, pk=None):
        order = self.get_object()
        ticket = send_kot(order, request.user)
        log_action(request, "order.sent_to_kitchen", order, {"dishes": [_dish(line) for line in ticket.lines.all()]})
        return Response(KitchenTicketSerializer(ticket).data)

    @action(detail=True, methods=["post"])
    def collect_payment(self, request, pk=None):
        data = _read(CollectSerializer, request)
        reject_other_restaurants(data, request.restaurant)
        order = self.get_object()
        before = {payment.pk for payment in order.payments.all()}
        was_credit, old_discount = order.on_credit, order.discount
        membership = getattr(request, "membership", None)
        order = collect_payment(
            order,
            data.get("payment_mode") or "",
            request.user,
            payments=data.get("payments"),
            request_id=data.get("request_id"),
            on_credit=data["on_credit"],
            customer=data.get("customer"),
            customer_name=data.get("customer_name") or "",
            customer_phone=data.get("customer_phone") or "",
            may_open_credit=membership is None or membership.has_permission("billing", "Create"),
            discount=data.get("discount"),
        )
        paid = [payment for payment in order.payments.all() if payment.pk not in before]
        if order.discount != old_discount:
            log_action(request, "order.discounted", order, {"discount": [old_discount, order.discount], "total": order.total})
        if paid:
            log_action(
                request,
                "order.payment",
                order,
                {
                    "paid": sum(payment.amount for payment in paid),
                    "methods": {payment.method: payment.amount for payment in paid},
                    "left": order.balance,
                },
            )
        if order.on_credit and not was_credit:
            log_action(
                request,
                "order.credit",
                order,
                {"on_credit": order.balance, "customer": order.customer.name, "phone": order.customer.phone},
            )
        return Response(StaffOrderSerializer(order).data)

    @action(detail=True, methods=["post"], url_path="edit-bill", permission_scope="billing", permission_action="Edit")
    def edit_bill(self, request, pk=None):
        order = self.get_object()
        data = _read(EditBillSerializer, request)
        known = data.get("request_id") and order.edits.filter(request_id=data["request_id"]).exists()
        edit = edit_bill(order, data, request.user)
        if not known:
            log_action(
                request,
                "order.edited",
                order,
                {"reason": edit.reason, "changes": edit.changes, "total": [edit.total_before, edit.total_after]},
            )
        return Response(StaffOrderSerializer(self.get_object()).data)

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
        return Response(StaffOrderSerializer(order).data)

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        order = self.get_object()
        status_value = request.data.get("status")
        if status_value not in dict(Order.Status.choices):
            return Response({"detail": "Invalid status"}, status=400)
        if status_value == Order.Status.CANCELLED and order.status != Order.Status.CANCELLED:
            return self.cancel(request, pk=pk)
        before = order.get_status_display()
        order = change_status(order, status_value, request.user)
        log_action(request, "order.status_changed", order, {"status": [before, order.get_status_display()]})
        return Response(StaffOrderSerializer(order).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        order = self.get_object()
        already, locked = order.status == Order.Status.CANCELLED, order.locked
        reason = str(request.data.get("reason") or "").strip()
        membership = getattr(request, "membership", None)
        if locked and not already and membership and not membership.has_permission("billing", "Refund"):
            raise PermissionDenied("This bill is locked. Only someone who may give refunds can reverse it")
        order = cancel_order(order, user=request.user, reason=reason)
        if not already:
            payload = {"total": order.total, "to_give_back": order.refund_due}
            log_action(request, "order.reversed" if locked else "order.cancelled", order, {**payload, "reason": reason} if reason else payload)
        return Response(StaffOrderSerializer(order).data)


class KitchenViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "kitchen"
    queryset = KitchenTicket.objects.select_related("order__table").prefetch_related("lines")
    serializer_class = KitchenTicketSerializer
    http_method_names = ["get", "patch", "head", "options"]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action == "list":
            # The screen reloads at every change, so tickets finished on earlier days stay out of it.
            yesterday = timezone.now() - timedelta(hours=24)
            qs = qs.exclude(order__status=Order.Status.CANCELLED).exclude(
                stage=KitchenTicket.Stage.COMPLETED, updated_at__lt=yesterday
            )
        return qs

    @action(
        detail=True, methods=["patch"], url_path="items/(?P<line>[0-9a-f-]{36})", permission_action="Edit"
    )
    def mark_item(self, request, pk=None, line=None):
        """Mark one dish ready, or take the mark back, without touching the others."""
        ready = request.data.get("ready")
        if not isinstance(ready, bool):
            raise serializers.ValidationError({"ready": "Send true or false"})
        ticket = self.get_object()
        before = ticket.get_stage_display()
        dish = mark_dish(ticket, line, ready)
        payload = {"dish": dish.name}
        if before != ticket.get_stage_display():
            payload["stage"] = [before, ticket.get_stage_display()]
        log_action(request, "kitchen.dish_ready" if ready else "kitchen.dish_not_ready", ticket.order, payload)
        return Response(KitchenTicketSerializer(ticket).data)

    def partial_update(self, request, *args, **kwargs):
        ticket = self.get_object()
        stage = request.data.get("stage")
        if stage:
            before = ticket.get_stage_display()
            advance_ticket(ticket, stage)
            log_action(
                request, "kitchen.stage_changed", ticket.order, {"stage": [before, ticket.get_stage_display()]}
            )
        return Response(KitchenTicketSerializer(ticket).data)
