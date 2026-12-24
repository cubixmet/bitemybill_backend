import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied
from rest_framework.response import Response

from apps.accounting.forms import MONEY_FIELDS, MoneyForm, period, read_form, read_request_id
from apps.common.audit import log_action
from apps.common.errors import friendly_errors
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.documents.services import delete_attachments
from apps.inventory.models import (
    WasteEntry,
    InventoryItem,
    InventoryLedger,
    ItemUnit,
    PurchaseItem,
    PurchaseOrder,
    PurchasePayment,
    StockReturn,
    Supplier,
    SupplierPayment,
    Unit,
)
from apps.inventory.services import (
    approve_return,
    create_return,
    credit_return,
    post_ledger,
    receive_purchase,
    reject_return,
    set_item_cost,
    settle_purchase,
)
from apps.inventory.suppliers import (
    find_suppliers,
    merge_suppliers,
    pay_supplier,
    similar_suppliers,
    supplier_refund,
    supplier_statement,
    undo_payment,
    use_credit,
)
from apps.inventory.units import UnitBook
from apps.inventory.waste import approve_waste, may_decide, reject_waste, report_waste
from apps.inventory.waste_report import waste_report
from apps.production.models import Recipe
from apps.restaurants.models import Restaurant


def _uuid(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _day(data, name, default):
    value = data.get(name)
    if not value:
        return default
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise serializers.ValidationError({name: "Enter a date as YYYY-MM-DD"})


class UnitSerializer(serializers.ModelSerializer):
    class Meta:
        model = Unit
        fields = ("id", "code", "name", "kind", "to_base")


class PackSerializer(serializers.ModelSerializer):
    class Meta:
        model = ItemUnit
        fields = ("code", "factor")
        extra_kwargs = {"factor": {"min_value": Decimal("0.000001")}}


class InventoryItemSerializer(serializers.ModelSerializer):
    unit_code = serializers.CharField(source="unit.code", read_only=True)
    packs = PackSerializer(many=True, required=False)
    # Stock on hand when the item is first added.
    opening_quantity = serializers.DecimalField(
        max_digits=14, decimal_places=4, min_value=Decimal("0"), write_only=True, required=False
    )

    class Meta:
        model = InventoryItem
        fields = (
            "id",
            "name",
            "sku",
            "category",
            "unit",
            "unit_code",
            "quantity",
            "minimum",
            "cost",
            "supplier_name",
            "expiry",
            "process_waste_pct",
            "process_waste_note",
            "packs",
            "opening_quantity",
        )
        read_only_fields = ("quantity",)
        extra_kwargs = {"cost": {"min_value": Decimal("0")}, "minimum": {"min_value": Decimal("0")}}

    def validate_name(self, value):
        others = InventoryItem.objects.filter(
            restaurant=self.context["request"].restaurant, name=value, deleted_at__isnull=True
        )
        if self.instance:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise serializers.ValidationError("You already have a stock item with this name")
        return value

    def validate_unit(self, unit):
        """Changing kg to g would turn 10 kg on record into 10 g."""
        if self.instance and unit != self.instance.unit and self.instance.ledger.exists():
            raise serializers.ValidationError("This item has stock history, so its unit cannot change. Add a new item")
        return unit

    def validate_packs(self, rows):
        codes = [row["code"].strip().lower() for row in rows]
        if len(set(codes)) != len(codes):
            raise serializers.ValidationError("Each pack needs its own name")
        return rows

    def _check_packs_in_use(self, rows):
        """A recipe that counts in bags cannot take stock once "bag" is gone."""
        kept = {row["code"].strip().lower() for row in rows}
        for pack in self.instance.packs.all():
            if pack.code.lower() in kept:
                continue
            recipe = Recipe.objects.filter(
                ingredients__inventory_item=self.instance, ingredients__unit_code__iexact=pack.code
            ).first()
            user = recipe or self.instance.menu_items.filter(stock_unit__iexact=pack.code, deleted_at__isnull=True).first()
            if user:
                raise serializers.ValidationError({"packs": f"{user.name} uses {pack.code}. Change its unit first"})

    def validate(self, attrs):
        if self.instance and "packs" in attrs:
            self._check_packs_in_use(attrs["packs"])
        unit = attrs.get("unit") or self.instance.unit
        book = UnitBook()
        for row in attrs.get("packs", []):
            shared = book.find(row["code"])
            if shared and shared.kind == unit.kind:
                raise serializers.ValidationError(
                    {"packs": f"{shared.code} already converts to {unit.code}. Use another name for the pack"}
                )
        return attrs

    def _save_packs(self, item, packs):
        item.packs.all().delete()
        ItemUnit.objects.bulk_create(ItemUnit(item=item, code=p["code"].strip(), factor=p["factor"]) for p in packs)
        getattr(item, "_prefetched_objects_cache", {}).clear()

    @transaction.atomic
    def create(self, validated):
        packs = validated.pop("packs", [])
        opening = validated.pop("opening_quantity", None)
        item = super().create(validated)
        self._save_packs(item, packs)
        if opening:
            post_ledger(
                restaurant=item.restaurant,
                item=item,
                entry_type=InventoryLedger.Type.OPENING,
                quantity=opening,
                user=self.context["request"].user,
                note="Opening stock",
            )
        return item

    @transaction.atomic
    def update(self, instance, validated):
        packs = validated.pop("packs", None)
        validated.pop("opening_quantity", None)
        cost = validated.pop("cost", None)
        item = super().update(instance, validated)
        if cost is not None:
            set_item_cost(item, cost, user=self.context["request"].user)
        if packs is not None:
            self._save_packs(item, packs)
        return item


class LedgerSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)
    unit_code = serializers.CharField(source="item.unit.code", read_only=True)
    waste_kind_label = serializers.SerializerMethodField()
    waste_reason_label = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = InventoryLedger
        fields = (
            "id",
            "item",
            "item_name",
            "unit_code",
            "entry_type",
            "quantity",
            "balance_after",
            "unit_cost",
            "amount",
            "reference",
            "note",
            "waste_kind",
            "waste_reason",
            "waste_kind_label",
            "waste_reason_label",
            "source_type",
            "source_id",
            "occurred_on",
            "responsible",
            "user_name",
            "created_at",
        )

    def get_user_name(self, obj):
        user = obj.created_by
        return (user.display_name or user.email or "") if user else ""

    def get_waste_kind_label(self, obj):
        return obj.get_waste_kind_display() if obj.waste_kind else ""

    def get_waste_reason_label(self, obj):
        return obj.get_waste_reason_display() if obj.waste_reason else ""


class SupplierSerializer(serializers.ModelSerializer):
    outstanding = serializers.SerializerMethodField()
    # Set after the person has seen the matching supplier and still wants a new one.
    add_anyway = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = Supplier
        fields = (
            "id", "name", "contact", "phone", "email", "address", "payment_terms", "gstin", "outstanding", "add_anyway"
        )

    def validate_gstin(self, value):
        from apps.restaurants.serializers import clean_gstin

        return clean_gstin(value)

    def validate(self, attrs):
        if attrs.pop("add_anyway", False) or not {"name", "phone", "gstin"} & set(attrs):
            return attrs
        details = {key: attrs.get(key) for key in ("name", "phone", "gstin")}
        if self.instance:
            # While editing, compare only what changed.
            details = {k: v for k, v in details.items() if v and v != getattr(self.instance, k)}
        matches = similar_suppliers(
            self.context["request"].restaurant, **details, skip=self.instance.pk if self.instance else None
        )
        same = [match for match in matches if match["certain"]]
        if same:
            raise serializers.ValidationError(
                {"detail": f"{same[0]['name']} is already in your list ({same[0]['reason'].lower()})", "matches": same}
            )
        return attrs

    def get_outstanding(self, obj):
        return obj.outstanding_balance()


class PurchaseLineSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)
    unit_code = serializers.CharField(required=False, allow_blank=True, max_length=16)
    stock_unit = serializers.CharField(source="item.unit.code", read_only=True)
    line_amount = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseItem
        fields = (
            "id",
            "item",
            "item_name",
            "unit_code",
            "quantity",
            "unit_cost",
            "stock_unit",
            "factor",
            "line_amount",
            "received_qty",
        )
        read_only_fields = ("id", "item_name", "factor", "line_amount", "received_qty")
        extra_kwargs = {
            "quantity": {"min_value": Decimal("0.0001")},
            "unit_cost": {"min_value": Decimal("0")},
        }

    def validate(self, attrs):
        # A PATCH skips the usual check, but every line is saved whole.
        missing = [name for name in ("item", "quantity", "unit_cost") if name not in attrs]
        if missing:
            raise serializers.ValidationError({name: "This field is required" for name in missing})
        try:
            attrs["factor"] = UnitBook().factor(attrs.get("unit_code"), attrs["item"])
        except ValueError as exc:
            raise serializers.ValidationError({"unit_code": str(exc)}) from exc
        return attrs

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["unit_code"] = data["unit_code"] or data["stock_unit"]
        return data

    def get_line_amount(self, obj):
        return obj.line_amount


class PurchasePaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = PurchasePayment
        fields = ("id", "amount", "method", "paid_at", "note", "reference", "source", "created_at")
        read_only_fields = ("id", "source", "created_at")


class SupplierPaymentForm(MoneyForm):
    bills = serializers.ListField(child=serializers.UUIDField(), required=False)
    as_advance = serializers.BooleanField(required=False, default=False)


class SupplierPaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = SupplierPayment
        fields = (*MONEY_FIELDS, "supplier", "kind", "advance_amount")


class UseCreditForm(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01"), required=False, allow_null=True
    )


class PurchaseSerializer(serializers.ModelSerializer):
    lines = PurchaseLineSerializer(many=True, required=False)
    payments = PurchasePaymentSerializer(many=True, read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    pending_amount = serializers.SerializerMethodField()
    raised_by = serializers.SerializerMethodField()
    number = serializers.CharField(required=False, allow_blank=True, max_length=32)

    class Meta:
        model = PurchaseOrder
        fields = (
            "id",
            "supplier",
            "supplier_name",
            "number",
            "status",
            "is_credit",
            "payment_status",
            "amount_paid",
            "returned_amount",
            "pending_amount",
            "tax_rate",
            "total",
            "due_date",
            "notes",
            "lines",
            "payments",
            "raised_by",
            "created_at",
        )
        read_only_fields = ("total", "amount_paid", "returned_amount", "payment_status")
        extra_kwargs = {"tax_rate": {"min_value": Decimal("0")}}

    def validate_status(self, value):
        """Receiving and paying have their own actions, which also move stock and money."""
        current = self.instance.status if self.instance else None
        if value == current:
            return value
        status = PurchaseOrder.Status
        if value in (status.RECEIVED, status.PAID):
            raise serializers.ValidationError("Use Receive or Settle instead of changing the status")
        if current in (status.RECEIVED, status.PAID):
            raise serializers.ValidationError("These goods are already in stock. Record a purchase return instead")
        if self.instance and self.instance.amount_paid > 0:
            raise serializers.ValidationError("This purchase already has payments")
        return value

    def validate(self, attrs):
        po = self.instance
        if po and (po.status in (PurchaseOrder.Status.RECEIVED, PurchaseOrder.Status.PAID) or po.amount_paid > 0):
            locked = {"supplier", "lines", "tax_rate", "is_credit"} & set(attrs)
            if locked:
                raise serializers.ValidationError(
                    {name: "Cannot be changed after goods are received or paid for" for name in locked}
                )
        return attrs

    def get_pending_amount(self, obj):
        return obj.pending_amount

    def get_raised_by(self, obj):
        if obj.created_by_id:
            return getattr(obj.created_by, "display_name", None) or getattr(obj.created_by, "email", "")
        return ""

    def _sync_lines(self, po, lines):
        po.lines.all().delete()
        for row in lines:
            PurchaseItem.objects.create(
                purchase=po,
                item=row["item"],
                quantity=row["quantity"],
                unit_cost=row["unit_cost"],
                unit_code=row.get("unit_code") or "",
                factor=row["factor"],
                received_qty=row.get("received_qty") or Decimal("0"),
            )
        po.recompute_total(save=True)

    def create(self, validated):
        lines = validated.pop("lines", [])
        # Default credit purchase unless explicitly cash
        if "is_credit" not in validated:
            validated["is_credit"] = True
        po = PurchaseOrder.objects.create(**validated)
        if lines:
            self._sync_lines(po, lines)
        else:
            po.recompute_total(save=True)
        return po

    def update(self, instance, validated):
        lines = validated.pop("lines", None)
        for k, v in validated.items():
            setattr(instance, k, v)
        instance.save()
        if lines is not None:
            if instance.status == PurchaseOrder.Status.RECEIVED:
                raise serializers.ValidationError("Cannot change lines after goods are received")
            self._sync_lines(instance, lines)
        else:
            instance.recompute_total(save=True)
        return instance


class ReturnSerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)
    stock_unit = serializers.CharField(source="item.unit.code", read_only=True)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True, default="")
    purchase_number = serializers.CharField(source="purchase.number", read_only=True, default="")
    raised_by = serializers.SerializerMethodField()
    # The unit the quantity was typed in. It is stored in the item's stock unit.
    unit_code = serializers.CharField(required=False, allow_blank=True, write_only=True)

    class Meta:
        model = StockReturn
        fields = (
            "id",
            "supplier",
            "supplier_name",
            "purchase",
            "purchase_number",
            "item",
            "item_name",
            "quantity",
            "unit_code",
            "stock_unit",
            "reason",
            "note",
            "value",
            "credited_amount",
            "unused_credit",
            "status",
            "raised_by",
            "created_at",
        )
        read_only_fields = ("value", "credited_amount", "unused_credit", "status")
        extra_kwargs = {"reason": {"required": True, "allow_blank": False}}

    def get_raised_by(self, obj):
        user = obj.created_by
        return (user.display_name or user.email or "") if user else ""


class UnitViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "inventory"
    queryset = Unit.objects.all()
    serializer_class = UnitSerializer
    # Units are shared by every restaurant, so one restaurant must not edit them.
    http_method_names = ["get", "head", "options"]

    def get_queryset(self):
        return Unit.objects.all()


class ItemViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "inventory"
    queryset = InventoryItem.objects.select_related("unit").prefetch_related("packs")
    serializer_class = InventoryItemSerializer
    search_fields = ["name", "sku"]

    def perform_destroy(self, instance):
        """Hide the item and keep its history, so past stock and costs stay true."""
        if instance.quantity:
            raise serializers.ValidationError({"detail": "Bring the stock to zero before removing this item"})
        if (
            instance.recipeingredient_set.exists()
            or instance.produced_by_recipes.exists()
            or instance.menu_items.filter(deleted_at__isnull=True).exists()
        ):
            raise serializers.ValidationError({"detail": "A recipe or dish still uses this item"})
        coming = PurchaseItem.objects.filter(
            item=instance, purchase__status__in=(PurchaseOrder.Status.DRAFT, PurchaseOrder.Status.ORDERED)
        )
        if coming.exists() or instance.stockreturn_set.filter(status=StockReturn.Status.OPEN).exists():
            raise serializers.ValidationError({"detail": "A purchase or return of this item is still open"})
        instance.deleted_at = timezone.now()
        instance.save(update_fields=["deleted_at", "updated_at"])

    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None):
        item = self.get_object()
        try:
            qty = Decimal(str(request.data.get("quantity")))
        except InvalidOperation:
            qty = Decimal("NaN")
        if not qty.is_finite() or qty == 0:
            raise serializers.ValidationError({"quantity": "Enter how much to add or remove"})
        note = request.data.get("note") or "Adjustment"
        try:
            entry = post_ledger(
                restaurant=request.restaurant,
                item=item,
                entry_type=InventoryLedger.Type.ADJUSTMENT,
                quantity=qty,
                user=request.user,
                note=note,
                request_id=read_request_id(request),
            )
        except ValueError as exc:
            raise serializers.ValidationError({"detail": str(exc)}) from exc
        log_action(request, "inventory.adjusted", item, {"quantity": str(qty)})
        return Response(LedgerSerializer(entry).data)

    @action(detail=True, methods=["post"], permission_action="View")
    def waste(self, request, pk=None):
        """
        Report wastage of this stock item. Stock changes when someone else approves it.

        kind: process (peel/shell/trim) | loss (leftover/expired/spoiled)
        reason: peel, shell, trimming, leftover, expired, spoiled, ...
        quantity: positive amount wasted, in unit_code or the stock unit
        occurred_on, responsible: when it happened and who answers for it
        request_id: sent by the form so a double click is counted once
        """
        membership = getattr(request, "membership", None)
        # Cooks may change stock but not add items. They are the ones who see the waste.
        if membership and not any(membership.has_permission("inventory", act) for act in ("Create", "Edit")):
            raise PermissionDenied("Your role cannot report waste")
        item = self.get_object()
        try:
            qty = Decimal(str(request.data.get("quantity") or "0"))
        except (InvalidOperation, TypeError):
            raise serializers.ValidationError({"quantity": "Enter a valid quantity"})
        kind = (request.data.get("waste_kind") or request.data.get("kind") or "").strip()
        reason = (request.data.get("waste_reason") or request.data.get("reason") or "").strip()
        note = request.data.get("note") or ""
        reference = request.data.get("reference") or ""
        occurred_on = _day(request.data, "occurred_on", timezone.localdate())
        if occurred_on > timezone.localdate():
            raise serializers.ValidationError({"occurred_on": "The date cannot be in the future"})
        if not qty.is_finite():
            raise serializers.ValidationError({"quantity": "Enter a valid quantity"})
        try:
            entry = report_waste(
                restaurant=request.restaurant,
                item=item,
                quantity=qty,
                unit_code=str(request.data.get("unit_code") or ""),
                waste_kind=kind,
                waste_reason=reason,
                user=request.user,
                note=str(note)[:255],
                reference=str(reference)[:80],
                request_id=read_request_id(request),
                occurred_on=occurred_on,
                responsible=str(request.data.get("responsible") or "").strip()[:120],
            )
        except ValueError as exc:
            raise serializers.ValidationError({"detail": str(exc)}) from exc
        log_action(
            request,
            "inventory.waste_reported",
            item,
            {"quantity": str(qty), "waste_kind": kind, "waste_reason": reason},
        )
        return Response(WasteEntrySerializer(entry, context=self.get_serializer_context()).data, status=201)

    @action(detail=True, methods=["get"], url_path="cost-history")
    def cost_history(self, request, pk=None):
        """Per-purchase unit cost history so price differences over time are visible."""
        item = self.get_object()
        rows = (
            PurchaseItem.objects.filter(item=item, purchase__restaurant=request.restaurant)
            .exclude(purchase__status=PurchaseOrder.Status.CANCELLED)
            .select_related("purchase", "purchase__supplier")
            .order_by("-purchase__created_at", "-created_at")[:50]
        )
        data = [
            {
                "purchase_id": str(r.purchase_id),
                "number": r.purchase.number,
                "supplier": r.purchase.supplier.name if r.purchase.supplier_id else "",
                "date": r.purchase.created_at.date().isoformat(),
                "quantity": r.quantity,
                "unit_code": r.unit_code or item.unit.code,
                "unit_cost": r.unit_cost,
                "stock_unit_cost": (r.unit_cost / r.factor).quantize(Decimal("0.000001")),
                "line_amount": r.line_amount,
                "payment_status": r.purchase.payment_status,
                "is_credit": r.purchase.is_credit,
            }
            for r in rows
        ]
        return Response(data)


class WasteEntrySerializer(serializers.ModelSerializer):
    item_name = serializers.CharField(source="item.name", read_only=True)
    stock_unit = serializers.CharField(source="item.unit.code", read_only=True)
    in_stock = serializers.DecimalField(source="item.quantity", max_digits=14, decimal_places=4, read_only=True)
    waste_kind_label = serializers.CharField(source="get_waste_kind_display", read_only=True)
    waste_reason_label = serializers.CharField(source="get_waste_reason_display", read_only=True)
    submitted_by = serializers.CharField(source="created_by.name", read_only=True, default="")
    decided_by = serializers.CharField(source="decided_by.name", read_only=True, default="")
    value = serializers.SerializerMethodField()
    # Whether the person asking may approve or reject this one.
    can_decide = serializers.SerializerMethodField()

    class Meta:
        model = WasteEntry
        fields = (
            "id", "item", "item_name", "quantity", "unit_code", "stock_quantity", "stock_unit", "in_stock",
            "waste_kind", "waste_kind_label", "waste_reason", "waste_reason_label", "note", "reference",
            "occurred_on", "responsible", "status", "submitted_by", "created_at", "decided_by", "decided_at",
            "decision_note", "value", "can_decide",
        )  # fmt: skip

    def get_value(self, entry):
        """What it cost. Until it is approved, at today's cost. Nothing when the cost was never entered."""
        if entry.movement_id:
            return entry.movement.amount
        return (entry.stock_quantity * entry.item.cost).quantize(Decimal("0.01")) if entry.item.cost else None

    def get_can_decide(self, entry):
        request = self.context["request"]
        waiting = entry.status == WasteEntry.Status.PENDING
        return waiting and may_decide(entry, request.user, getattr(request, "membership", None))


class WasteEntryViewSet(TenantModelViewSet):
    """Waste that was reported: what waits, and who decided what."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "inventory"
    queryset = WasteEntry.objects.select_related("item__unit", "created_by", "decided_by", "movement")
    serializer_class = WasteEntrySerializer
    http_method_names = ["get", "post", "head", "options"]
    filterset_fields = ["status", "item", "waste_kind", "waste_reason"]

    def create(self, request, *args, **kwargs):
        raise MethodNotAllowed("POST", "Report waste on its stock item")

    def list(self, request, *args, **kwargs):
        rows, params = self.filter_queryset(self.get_queryset()), request.query_params
        if params.get("from"):
            rows = rows.filter(occurred_on__gte=_day(params, "from", None))
        if params.get("to"):
            rows = rows.filter(occurred_on__lte=_day(params, "to", None))
        return Response(self.get_serializer(rows[:500], many=True).data)

    def _decide(self, request, decide, name):
        entry = self.get_object()
        if not may_decide(entry, request.user, getattr(request, "membership", None)):
            raise PermissionDenied("Someone else has to approve or reject the waste you reported")
        try:
            decide(entry, user=request.user, note=str(request.data.get("note") or ""))
        except ValueError as exc:
            raise serializers.ValidationError({"detail": str(exc)}) from exc
        about = {"quantity": f"{entry.quantity.normalize():f} {entry.unit_code}", "note": entry.decision_note}
        log_action(request, f"inventory.waste_{name}", entry, about)
        return Response(self.get_serializer(self.get_object()).data)

    @action(detail=True, methods=["post"], permission_action="Approve")
    def approve(self, request, pk=None):
        return self._decide(request, approve_waste, "approved")

    @action(detail=True, methods=["post"], permission_action="Approve")
    def reject(self, request, pk=None):
        return self._decide(request, reject_waste, "rejected")


class LedgerViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "inventory"
    queryset = InventoryLedger.objects.select_related("item__unit", "created_by")
    serializer_class = LedgerSerializer
    http_method_names = ["get", "head", "options"]
    filterset_fields = ["entry_type", "waste_kind", "waste_reason", "item"]
    ordering_fields = ["created_at", "quantity"]
    ordering = ["-created_at"]

    def list(self, request, *args, **kwargs):
        """Newest first, 500 at a time. Every sale adds rows, so this must stay bounded."""
        try:
            limit = min(max(int(request.query_params.get("limit", 500)), 1), 1000)
            offset = max(int(request.query_params.get("offset", 0)), 0)
        except ValueError:
            raise serializers.ValidationError({"detail": "limit and offset must be numbers"})
        rows = self.filter_queryset(self.get_queryset())
        params = request.query_params
        if params.get("from"):
            rows = rows.filter(occurred_on__gte=_day(params, "from", None))
        if params.get("to"):
            rows = rows.filter(occurred_on__lte=_day(params, "to", None))
        return Response(self.get_serializer(rows[offset : offset + limit], many=True).data)

    @action(detail=False, methods=["get"], url_path="waste-report")
    def waste_report(self, request):
        to = _day(request.query_params, "to", timezone.localdate())
        start = _day(request.query_params, "from", to - timedelta(days=29))
        if start > to:
            raise serializers.ValidationError({"from": "The start date is after the end date"})
        return Response(waste_report(request.restaurant, date_from=start, date_to=to))

    @action(detail=False, methods=["get"], url_path="waste-meta")
    def waste_meta(self, request):
        """Reason catalogs for the wastage UI."""
        return Response(
            {
                "kinds": [
                    {"value": c, "label": l} for c, l in InventoryLedger.WasteKind.choices
                ],
                "process_reasons": [
                    {"value": c, "label": l}
                    for c, l in InventoryLedger.WasteReason.choices
                    if c in InventoryLedger.PROCESS_REASONS
                ],
                "loss_reasons": [
                    {"value": c, "label": l}
                    for c, l in InventoryLedger.WasteReason.choices
                    if c in InventoryLedger.LOSS_REASONS
                ],
            }
        )


class SupplierViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "procurement"
    permission_action = None
    queryset = Supplier.objects.all()
    serializer_class = SupplierSerializer
    filter_backends = []

    def list(self, request, *args, **kwargs):
        rows = self.get_queryset().order_by("-created_at")
        text = (request.query_params.get("search") or "").strip()
        return Response(self.get_serializer(find_suppliers(rows, text) if text else rows, many=True).data)

    @action(detail=False, methods=["get"])
    def similar(self, request):
        """Suppliers that may be the one being typed in."""
        query = {key: request.query_params.get(key, "") for key in ("name", "phone", "gstin")}
        return Response(similar_suppliers(request.restaurant, **query))

    @action(detail=True, methods=["get"])
    def statement(self, request, pk=None):
        return Response(supplier_statement(self.get_object(), *period(request.query_params, days=90)))

    @action(detail=True, methods=["post"])
    def pay(self, request, pk=None):
        supplier = self.get_object()
        with friendly_errors():
            payment = pay_supplier(supplier, read_form(SupplierPaymentForm, request), user=request.user)
        log_action(request, "supplier.paid", supplier, {"amount": str(payment.amount)})
        return Response(SupplierPaymentSerializer(payment).data, status=201)

    @action(detail=True, methods=["post"], permission_action="Edit")
    def refund(self, request, pk=None):
        supplier = self.get_object()
        with friendly_errors():
            payment = supplier_refund(supplier, read_form(MoneyForm, request), user=request.user)
        log_action(request, "supplier.money_back", supplier, {"amount": str(payment.amount)})
        return Response(SupplierPaymentSerializer(payment).data, status=201)

    @action(detail=True, methods=["post"], url_path="undo-payment", permission_action="Approve")
    def undo_payment(self, request, pk=None):
        supplier = self.get_object()
        payment = supplier.money.filter(pk=_uuid(request.data.get("payment"))).first()
        if payment is None:
            raise serializers.ValidationError({"detail": "Payment not found"})
        with friendly_errors():
            amount = payment.amount
            undo_payment(payment, user=request.user)
        log_action(request, "supplier.payment_undone", supplier, {"amount": str(amount)})
        return Response({"ok": True})

    @action(detail=True, methods=["post"], permission_action="Approve")
    def merge(self, request, pk=None):
        """Move everything from the duplicate in `extra` to this supplier."""
        keep = self.get_object()
        extra = Supplier.objects.filter(restaurant=request.restaurant, pk=_uuid(request.data.get("extra"))).first()
        if extra is None:
            raise serializers.ValidationError({"detail": "Choose the duplicate supplier"})
        name = extra.name
        with friendly_errors():
            merge_suppliers(keep, extra)
        log_action(request, "supplier.merged", keep, {"from": name})
        return Response(self.get_serializer(self.get_queryset().get(pk=keep.pk)).data)

    def get_queryset(self):
        from django.db.models import DecimalField, F, Q, Sum, Value
        from django.db.models.functions import Coalesce, Greatest

        qs = super().get_queryset()
        # Sum of max(total - amount_paid, 0) for unpaid/partial POs (matches outstanding_balance).
        return qs.annotate(
            outstanding_total=Coalesce(
                Sum(
                    Greatest(
                        F("purchase_orders__total")
                        - F("purchase_orders__amount_paid")
                        - F("purchase_orders__returned_amount"),
                        Value(0),
                    ),
                    filter=(
                        ~Q(purchase_orders__status=PurchaseOrder.Status.CANCELLED)
                        & ~Q(purchase_orders__payment_status=PurchaseOrder.PaymentStatus.PAID)
                    ),
                ),
                Value(0),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        )


class PurchaseViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "procurement"
    queryset = PurchaseOrder.objects.select_related("supplier", "created_by").prefetch_related(
        "lines__item__unit", "payments"
    )
    serializer_class = PurchaseSerializer
    search_fields = ["number", "supplier__name"]

    def perform_create(self, serializer):
        restaurant = self.request.restaurant
        number = serializer.validated_data.get("number") or ""
        with transaction.atomic():
            if not number:
                # One more than the highest. Counting would repeat a number after a purchase is deleted.
                Restaurant.objects.select_for_update(no_key=True).get(pk=restaurant.pk)
                used = PurchaseOrder.objects.filter(restaurant=restaurant, number__regex=r"^PO-[0-9]{1,9}$")
                highest = max((int(text[3:]) for text in used.values_list("number", flat=True)), default=0)
                number = f"PO-{highest + 1:04d}"
            serializer.save(restaurant=restaurant, created_by=self.request.user, number=number)

    def perform_destroy(self, instance):
        if instance.payments.exists() or instance.lines.filter(received_qty__gt=0).exists():
            raise serializers.ValidationError(
                {"detail": "This purchase has received goods or payments, so it cannot be deleted"}
            )
        delete_attachments("purchase", instance)
        instance.delete()

    @action(detail=True, methods=["post"])
    def receive(self, request, pk=None):
        po = self.get_object()
        try:
            receive_purchase(po, user=request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        po.refresh_from_db()
        log_action(request, "purchase.received", po)
        return Response(PurchaseSerializer(po).data)

    @action(detail=True, methods=["post"])
    def settle(self, request, pk=None):
        """Partial or full payment against a credit / unpaid purchase."""
        po = self.get_object()
        try:
            amount = Decimal(str(request.data.get("amount")))
        except (InvalidOperation, TypeError):
            return Response({"detail": "Valid amount is required"}, status=400)
        paid_at = request.data.get("paid_at") or None
        if paid_at == "":
            paid_at = None
        try:
            payment = settle_purchase(
                po,
                amount=amount,
                method=request.data.get("method") or "cash",
                paid_at=paid_at,
                note=request.data.get("note") or "",
                reference=request.data.get("reference") or "",
                user=request.user,
                request_id=read_request_id(request),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        po.refresh_from_db()
        log_action(request, "purchase.settled", po, {"amount": str(payment.amount)})
        return Response(PurchaseSerializer(po).data)

    @action(detail=True, methods=["post"], url_path="use-credit")
    def use_credit(self, request, pk=None):
        """Settle with an advance or return credit the supplier already holds."""
        po = self.get_object()
        with friendly_errors():
            used = use_credit(po, amount=read_form(UseCreditForm, request).get("amount"), user=request.user)
        log_action(request, "purchase.credit_used", po, {"amount": str(used)})
        return Response(PurchaseSerializer(self.get_queryset().get(pk=po.pk)).data)

    @action(detail=False, methods=["get"], url_path="payables")
    def payables(self, request):
        """Open credit / unpaid purchases with pending amounts."""
        qs = (
            self.get_queryset()
            .exclude(status=PurchaseOrder.Status.CANCELLED)
            .exclude(payment_status=PurchaseOrder.PaymentStatus.PAID)
            .order_by("due_date", "created_at")
        )
        data = PurchaseSerializer(qs, many=True).data
        total_pending = sum(Decimal(str(row.get("pending_amount") or 0)) for row in data)
        return Response({"results": data, "total_pending": total_pending})


class ReturnViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "inventory"
    permission_action = None
    queryset = StockReturn.objects.select_related("item__unit", "supplier", "purchase", "created_by")
    serializer_class = ReturnSerializer
    # A return changes only through its actions, which move the stock and the supplier's balance.
    http_method_names = ["get", "post", "head", "options"]

    def perform_create(self, serializer):
        try:
            serializer.instance = create_return(
                restaurant=self.request.restaurant, user=self.request.user, **serializer.validated_data
            )
        except ValueError as exc:
            raise serializers.ValidationError({"detail": str(exc)}) from exc
        log_action(self.request, "stock_return.raised", serializer.instance)

    def _resolve(self, name, change, **kwargs):
        ret = self.get_object()
        try:
            change(ret, user=self.request.user, **kwargs)
        except ValueError as exc:
            raise serializers.ValidationError({"detail": str(exc)}) from exc
        log_action(self.request, f"stock_return.{name}", ret, {"amount": str(ret.credited_amount)})
        return Response(self.get_serializer(ret).data)

    @action(detail=True, methods=["post"], permission_action="Approve")
    def approve(self, request, pk=None):
        return self._resolve("approved", approve_return)

    @action(detail=True, methods=["post"], permission_action="Approve")
    def reject(self, request, pk=None):
        return self._resolve("rejected", reject_return)

    @action(detail=True, methods=["post"], permission_action="Approve")
    def credit(self, request, pk=None):
        amount = request.data.get("amount")
        if amount is not None:
            try:
                amount = Decimal(str(amount))
            except InvalidOperation:
                amount = Decimal("NaN")
            if not amount.is_finite():
                raise serializers.ValidationError({"amount": "Enter a valid amount"})
        return self._resolve("credited", credit_return, amount=amount)
