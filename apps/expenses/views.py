from decimal import Decimal

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from apps.accounting import books
from apps.accounting.forms import MONEY_FIELDS, MoneyForm, read_form
from apps.common.audit import log_action
from apps.common.errors import friendly_errors
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.documents.services import delete_attachments
from apps.expenses.bills import (
    cancel_bill,
    confirm_bill,
    make_upcoming,
    pay_bill,
    rule_changed,
    undo_bill_payment,
)
from apps.expenses.defaults import ensure_default_expense_categories
from apps.expenses.models import Bill, BillPayment, Expense, ExpenseCategory, RecurringBill


class CategorySerializer(serializers.ModelSerializer):
    parent_name = serializers.CharField(source="parent.name", read_only=True, allow_null=True)
    full_path = serializers.CharField(read_only=True)
    is_parent = serializers.BooleanField(read_only=True)
    children_count = serializers.SerializerMethodField()

    class Meta:
        model = ExpenseCategory
        fields = (
            "id",
            "name",
            "parent",
            "parent_name",
            "full_path",
            "is_parent",
            "sort_order",
            "is_active",
            "children_count",
            "account",
        )

    def validate_account(self, account):
        if account and account.account_type != "expense":
            raise serializers.ValidationError("Choose an expense account")
        return account

    def get_children_count(self, obj):
        # Prefer prefetched children (avoids N+1 .count() queries).
        cache = getattr(obj, "_prefetched_objects_cache", None)
        if cache is not None and "children" in cache:
            return sum(1 for c in obj.children.all() if c.is_active)
        if hasattr(obj, "active_children_count"):
            return int(obj.active_children_count or 0)
        return obj.children.filter(is_active=True).count()

    def validate_parent(self, parent):
        if parent is None:
            return parent
        request = self.context.get("request")
        restaurant = getattr(request, "restaurant", None) if request else None
        if restaurant and parent.restaurant_id != restaurant.id:
            raise serializers.ValidationError("Parent must belong to this restaurant")
        if parent.parent_id:
            raise serializers.ValidationError("Only two category levels are allowed")
        return parent

    def validate(self, attrs):
        parent = attrs.get("parent", getattr(self.instance, "parent", None))
        name = attrs.get("name", getattr(self.instance, "name", None))
        request = self.context.get("request")
        restaurant = getattr(request, "restaurant", None) if request else None
        if restaurant and name:
            qs = ExpenseCategory.objects.filter(restaurant=restaurant, parent=parent, name=name)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({"name": "Category already exists under this parent"})
        return attrs


class ExpenseSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)
    category_path = serializers.CharField(source="category.full_path", read_only=True)
    parent_category = serializers.UUIDField(source="category.parent_id", read_only=True, allow_null=True)
    parent_category_name = serializers.CharField(source="category.parent.name", read_only=True, allow_null=True)

    class Meta:
        model = Expense
        fields = (
            "id",
            "category",
            "category_name",
            "category_path",
            "parent_category",
            "parent_category_name",
            "payee",
            "amount",
            "date",
            "method",
            "note",
            "receipt_name",
            "is_recurring",
            "approved",
        )
        extra_kwargs = {"amount": {"min_value": Decimal("0.01")}}

    def validate_category(self, category):
        # Prefer leaf categories; allow parent only if it has no children.
        if category.children.filter(is_active=True).exists():
            raise serializers.ValidationError(
                "Pick a subcategory (level 2). Parent categories like Rent / Tax / Event are groups only."
            )
        return category

    @transaction.atomic
    def create(self, validated):
        user = self.context["request"].user
        validated["account"] = books.payment_account(validated["restaurant"], validated.get("method"))
        obj = super().create(validated)
        books.post("expense", obj, user)
        log_action(self.context["request"], "expense.created", obj)
        return obj

    @transaction.atomic
    def update(self, instance, validated):
        if "method" in validated or instance.account_id is None:
            method = validated.get("method", instance.method)
            validated["account"] = books.payment_account(instance.restaurant, method)
        obj = super().update(instance, validated)
        books.post("expense", obj, self.context["request"].user)
        log_action(self.context["request"], "expense.updated", obj, {"amount": str(obj.amount)})
        return obj


class CategoryViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "expenses"
    queryset = ExpenseCategory.objects.select_related("parent").prefetch_related("children")
    serializer_class = CategorySerializer
    filterset_fields = ["parent", "is_active"]
    search_fields = ["name"]

    def get_queryset(self):
        from django.db.models import Count, Q

        qs = super().get_queryset().annotate(
            active_children_count=Count("children", filter=Q(children__is_active=True))
        )
        level = (self.request.query_params.get("level") or "").strip().lower()
        if level in ("1", "parent", "parents"):
            qs = qs.filter(parent__isnull=True)
        elif level in ("2", "child", "children", "leaf"):
            qs = qs.filter(parent__isnull=False)
        return qs

    @action(detail=False, methods=["post"])
    def seed_defaults(self, request):
        created = ensure_default_expense_categories(request.restaurant)
        return Response(
            {
                "created": len(created),
                "categories": CategorySerializer(
                    ExpenseCategory.objects.filter(restaurant=request.restaurant).select_related("parent"),
                    many=True,
                ).data,
            }
        )

    @action(detail=False, methods=["get"])
    def tree(self, request):
        parents = (
            ExpenseCategory.objects.filter(restaurant=request.restaurant, parent__isnull=True)
            .prefetch_related("children")
            .order_by("sort_order", "name")
        )
        data = []
        for p in parents:
            children = [c for c in p.children.all() if c.is_active]
            children.sort(key=lambda c: (c.sort_order, c.name))
            data.append(
                {
                    "id": str(p.id),
                    "name": p.name,
                    "is_active": p.is_active,
                    "sort_order": p.sort_order,
                    "children": [
                        {
                            "id": str(c.id),
                            "name": c.name,
                            "is_active": c.is_active,
                            "sort_order": c.sort_order,
                            "full_path": c.full_path,
                        }
                        for c in children
                    ],
                }
            )
        return Response(data)


class ExpenseViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "expenses"
    queryset = Expense.objects.select_related("category", "category__parent")
    serializer_class = ExpenseSerializer
    filterset_fields = ["category", "date", "approved", "category__parent"]
    search_fields = ["payee", "note", "category__name"]

    @transaction.atomic
    def perform_destroy(self, instance):
        books.unpost("expense", instance, self.request.user)
        delete_attachments("expense", instance)
        log_action(self.request, "expense.deleted", instance, {"payee": instance.payee, "amount": str(instance.amount)})
        instance.delete()


class RecurringBillSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.full_path", read_only=True)

    class Meta:
        model = RecurringBill
        fields = (
            "id",
            "category",
            "category_name",
            "payee",
            "amount",
            "frequency",
            "interval",
            "first_due",
            "ends_on",
            "remind_days",
            "note",
            "is_active",
        )
        extra_kwargs = {
            "amount": {"min_value": Decimal("0.01")},
            "interval": {"min_value": 1, "max_value": 365},
            "remind_days": {"max_value": 60},
        }

    def validate_first_due(self, day):
        if not self.instance and day < timezone.localdate() - timezone.timedelta(days=366):
            raise serializers.ValidationError("Start within the last year")
        return day

    def validate(self, attrs):
        ends = attrs.get("ends_on", getattr(self.instance, "ends_on", None))
        first = attrs.get("first_due", getattr(self.instance, "first_due", None))
        if ends and first and ends < first:
            raise serializers.ValidationError({"ends_on": "The end date is before the first due date"})
        return attrs


class RecurringBillViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "expenses"
    queryset = RecurringBill.objects.select_related("category__parent")
    serializer_class = RecurringBillSerializer

    def perform_create(self, serializer):
        super().perform_create(serializer)
        make_upcoming(self.request.restaurant)

    def perform_update(self, serializer):
        with transaction.atomic():
            rule_changed(serializer.save())

    def perform_destroy(self, instance):
        """Stop it. Bills already confirmed or paid stay."""
        with transaction.atomic():
            instance.is_active = False
            rule_changed(instance)
            instance.delete()


class BillPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = BillPayment
        fields = MONEY_FIELDS


class BillSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.full_path", read_only=True)
    status = serializers.CharField(read_only=True)
    balance = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    payments = BillPaymentSerializer(many=True, read_only=True)
    # Leave the amount open, for a bill that has not arrived yet.
    confirmed = serializers.BooleanField(write_only=True, required=False, default=True)

    class Meta:
        model = Bill
        fields = (
            "id",
            "recurring",
            "category",
            "category_name",
            "payee",
            "amount",
            "amount_paid",
            "balance",
            "bill_date",
            "due_date",
            "reference",
            "note",
            "status",
            "payments",
            "confirmed",
            "created_at",
        )
        read_only_fields = ("recurring", "amount_paid")
        extra_kwargs = {"amount": {"min_value": Decimal("0.01")}}

    def validate(self, attrs):
        if not self.instance and attrs.get("confirmed", True) and not attrs.get("amount"):
            raise serializers.ValidationError({"amount": "Enter the amount on the bill"})
        return attrs


class ConfirmForm(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    due_date = serializers.DateField(required=False, allow_null=True)
    bill_date = serializers.DateField(required=False, allow_null=True)
    reference = serializers.CharField(required=False, allow_blank=True, max_length=80)


class BillViewSet(TenantModelViewSet):
    """Bills to pay: upcoming, owed and paid."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "expenses"
    permission_action = None
    queryset = Bill.objects.select_related("category__parent").prefetch_related("payments")
    serializer_class = BillSerializer
    http_method_names = ["get", "post", "head", "options"]
    ordering = ["due_date"]

    def list(self, request, *args, **kwargs):
        make_upcoming(request.restaurant)
        rows = self.get_queryset().filter(cancelled_at__isnull=True)
        # Everything still open, and what was finished in the last 90 days.
        recent = timezone.localdate() - timezone.timedelta(days=90)
        open_bills = Q(confirmed_at__isnull=True) | Q(amount_paid__lt=F("amount"))
        rows = rows.filter(open_bills | Q(due_date__gte=recent) | Q(payments__paid_on__gte=recent)).distinct()
        return Response(self.get_serializer(rows.order_by("due_date", "created_at"), many=True).data)

    @transaction.atomic
    def perform_create(self, serializer):
        confirmed = serializer.validated_data.pop("confirmed", True)
        super().perform_create(serializer)
        if confirmed:
            with friendly_errors():
                confirm_bill(
                    serializer.instance, bill_date=serializer.instance.bill_date, user=self.request.user
                )
        log_action(self.request, "bill.created", serializer.instance)

    def _answer(self, name, bill, **payload):
        log_action(self.request, f"bill.{name}", bill, payload)
        return Response(self.get_serializer(self.get_queryset().get(pk=bill.pk)).data)

    @action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        bill = self.get_object()
        with friendly_errors():
            confirm_bill(bill, user=request.user, **read_form(ConfirmForm, request))
        return self._answer("confirmed", bill, amount=str(bill.amount))

    @action(detail=True, methods=["post"])
    def pay(self, request, pk=None):
        bill = self.get_object()
        with friendly_errors():
            payment = pay_bill(bill, read_form(MoneyForm, request), user=request.user)
        return self._answer("paid", bill, amount=str(payment.amount))

    @action(detail=True, methods=["post"], url_path="undo-payment", permission_action="Approve")
    def undo_payment(self, request, pk=None):
        bill = self.get_object()
        payment = next((p for p in bill.payments.all() if str(p.pk) == str(request.data.get("payment"))), None)
        if payment is None:
            raise serializers.ValidationError({"detail": "Payment not found"})
        amount = payment.amount
        with friendly_errors():
            undo_bill_payment(payment, user=request.user)
        return self._answer("payment_undone", bill, amount=str(amount))

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        bill = self.get_object()
        with friendly_errors():
            cancel_bill(bill, user=request.user)
        return self._answer("cancelled", bill)

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Everything the shop must pay, from every module the person may see."""
        from apps.expenses.payables import payables_summary

        return Response(payables_summary(request.restaurant, request.membership))
