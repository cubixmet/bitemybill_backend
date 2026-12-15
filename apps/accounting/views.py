import csv
import uuid
from datetime import date, timedelta

from django.http import HttpResponse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounting.books import books_status, closed_through, open_day, start_books
from apps.accounting.cashbook import (
    add_entry,
    as_decimal,
    cash_position,
    cashbook,
    close_day,
    match_lines,
    reopen_day,
    undo_entry,
)
from apps.accounting.defaults import PAYMENT_ACCOUNTS, ensure_chart_of_accounts
from apps.accounting.models import Account, DayClosing, JournalEntry, JournalLine
from apps.accounting.services import (
    balance_sheet,
    create_journal,
    gst_summary,
    ledger_for_account,
    parse_day,
    post_journal,
    profit_and_loss,
    reverse_journal,
    sync_operational_books,
    trial_balance,
)
from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet


class AccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = Account
        fields = (
            "id",
            "code",
            "name",
            "account_type",
            "parent",
            "is_system",
            "is_active",
            "gst_applicable",
            "payment_kind",
        )
        read_only_fields = ("is_system",)

    def validate(self, attrs):
        account_type = attrs.get("account_type") or self.instance.account_type
        if attrs.get("payment_kind") and account_type != Account.Type.ASSET:
            raise serializers.ValidationError({"payment_kind": "Only an asset account can hold money"})
        if self.instance:
            fixed = {"code", "account_type", "payment_kind"} if self.instance.is_system else set()
            if self.instance.lines.exists():
                fixed |= {"account_type", "payment_kind"}
            changed = [name for name in fixed & set(attrs) if attrs[name] != getattr(self.instance, name)]
            if changed:
                raise serializers.ValidationError({name: "Cannot be changed on this account" for name in changed})
        return attrs


class JournalLineSerializer(serializers.ModelSerializer):
    account_code = serializers.CharField(source="account.code", read_only=True)
    account_name = serializers.CharField(source="account.name", read_only=True)

    class Meta:
        model = JournalLine
        fields = ("id", "account", "account_code", "account_name", "debit", "credit", "narration")


class JournalEntrySerializer(serializers.ModelSerializer):
    lines = JournalLineSerializer(many=True, read_only=True)
    total_debit = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    total_credit = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)

    class Meta:
        model = JournalEntry
        fields = (
            "id",
            "number",
            "date",
            "memo",
            "status",
            "reference",
            "source_type",
            "source_id",
            "posted_at",
            "lines",
            "total_debit",
            "total_credit",
            "created_at",
        )


class AccountViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"
    queryset = Account.objects.all()
    serializer_class = AccountSerializer
    filterset_fields = ["account_type", "is_active", "gst_applicable"]
    search_fields = ["code", "name"]

    def perform_destroy(self, instance):
        if instance.is_system or instance.lines.exists():
            raise serializers.ValidationError({"detail": "This account is in use. Make it inactive instead"})
        instance.delete()

    @action(detail=False, methods=["post"])
    def seed(self, request):
        created = ensure_chart_of_accounts(request.restaurant)
        return Response(
            {
                "created": len(created),
                "accounts": AccountSerializer(
                    Account.objects.filter(restaurant=request.restaurant), many=True
                ).data,
            }
        )

    @action(detail=True, methods=["get"])
    def ledger(self, request, pk=None):
        account = self.get_object()
        date_from = request.query_params.get("from")
        date_to = request.query_params.get("to")
        data = ledger_for_account(
            request.restaurant,
            account,
            date_from=parse_day(date_from) if date_from else None,
            date_to=parse_day(date_to) if date_to else None,
        )
        return Response(data)


class JournalViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"
    queryset = JournalEntry.objects.prefetch_related("lines__account")
    serializer_class = JournalEntrySerializer
    filterset_fields = ["status", "date"]
    search_fields = ["number", "memo", "reference"]
    # A journal is never edited. Posted entries are corrected with a reversal.
    http_method_names = ["get", "post", "delete", "head", "options"]

    def perform_destroy(self, instance):
        if instance.status != JournalEntry.Status.DRAFT:
            raise serializers.ValidationError({"detail": "Posted journals cannot be deleted. Reverse it instead"})
        instance.delete()

    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None):
        entry = self.get_object()
        try:
            reversal = reverse_journal(
                entry, user=request.user, entry_date=open_day(request.restaurant, timezone.localdate())
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.journal_reversed", entry, {"reversal": reversal.number})
        return Response(JournalEntrySerializer(reversal).data, status=201)

    def create(self, request, *args, **kwargs):
        lines = request.data.get("lines") or []
        try:
            day = parse_day(request.data.get("date"))
            closed = closed_through(request.restaurant)
            if closed and day <= closed:
                raise ValueError("That day is closed. Use a later date, or reopen it")
            entry = create_journal(
                restaurant=request.restaurant,
                entry_date=day,
                lines=lines,
                memo=request.data.get("memo") or "",
                reference=request.data.get("reference") or "",
                number=request.data.get("number"),
                post=bool(request.data.get("post", True)),
                user=request.user,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.journal_created", entry)
        return Response(JournalEntrySerializer(entry).data, status=201)

    @action(detail=True, methods=["post"])
    def post_entry(self, request, pk=None):
        entry = self.get_object()
        try:
            post_journal(entry, user=request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        return Response(JournalEntrySerializer(entry).data)


class TrialBalanceView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"

    def get(self, request):
        as_of = request.query_params.get("as_of")
        return Response(trial_balance(request.restaurant, as_of=parse_day(as_of) if as_of else None))


class ProfitAndLossView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"

    def get(self, request):
        today = timezone.localdate()
        date_from = parse_day(request.query_params.get("from") or f"{today.year}-01-01")
        date_to = parse_day(request.query_params.get("to") or str(today))
        return Response(profit_and_loss(request.restaurant, date_from=date_from, date_to=date_to))


class BalanceSheetView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"

    def get(self, request):
        as_of = request.query_params.get("as_of")
        return Response(balance_sheet(request.restaurant, as_of=parse_day(as_of) if as_of else None))


class GstReportView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"

    def get(self, request):
        today = timezone.localdate()
        date_from = parse_day(request.query_params.get("from") or date(today.year, today.month, 1).isoformat())
        date_to = parse_day(request.query_params.get("to") or str(today))
        return Response(gst_summary(request.restaurant, date_from=date_from, date_to=date_to))


class SyncBooksView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"
    permission_action = "Create"

    def post(self, request):
        """Post anything missing. Without dates it goes back 31 days."""
        data = request.data
        try:
            if data.get("date"):
                result = sync_operational_books(request.restaurant, day=parse_day(data["date"]), user=request.user)
            else:
                end = parse_day(data.get("to"))
                start = parse_day(data["from"]) if data.get("from") else end - timedelta(days=30)
                result = sync_operational_books(request.restaurant, date_from=start, date_to=end, user=request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.books_synced", request.restaurant, result)
        return Response(result)


class BooksStatusView(APIView):
    """Do the books agree with the shop's own records?"""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"

    def get(self, request):
        return Response(books_status(request.restaurant))


class StartBooksView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"
    permission_action = "Approve"

    def post(self, request):
        try:
            counted = {kind: as_decimal(request.data.get(kind) or 0) for kind in PAYMENT_ACCOUNTS}
            entry = start_books(request.restaurant, counted=counted, user=request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.books_started", entry, {kind: str(amount) for kind, amount in counted.items()})
        return Response(books_status(request.restaurant), status=201)


def _money_account(request, name):
    """A cash, bank, UPI or card account of this restaurant."""
    value = request.data.get(name)
    try:
        account = Account.objects.filter(restaurant=request.restaurant, pk=uuid.UUID(str(value))).first()
    except ValueError:
        account = None
    if account is None or not account.payment_kind:
        raise ValueError("Choose a cash, bank, UPI or card account")
    return account


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        raise ValueError("request_id is not valid") from None


class CashbookView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"

    def get(self, request):
        params = request.query_params
        try:
            end = parse_day(params.get("to"))
            start = parse_day(params.get("from")) if params.get("from") else end
            account = _uuid_or_none(params.get("account"))
        except ValueError:
            return Response({"detail": "Check the dates and the account"}, status=400)
        if start > end:
            return Response({"detail": "The start date is after the end date"}, status=400)
        as_file = params.get("export") == "csv"
        if as_file and not request.membership.has_permission("accounting", "Export"):
            return Response({"detail": "You cannot export the accounts"}, status=403)
        data = cashbook(
            request.restaurant,
            date_from=start,
            date_to=end,
            account=account,
            search=(params.get("q") or "").strip(),
            limit=100_000 if as_file else 1000,
        )
        return _cashbook_file(data) if as_file else Response(data)

    def post(self, request):
        """A transfer, other income, or money the owner put in or took out."""
        data = request.data
        try:
            kind = data.get("kind")
            entry = add_entry(
                request.restaurant,
                kind=kind,
                amount=as_decimal(data.get("amount")),
                day=parse_day(data.get("date")),
                account=_money_account(request, "account"),
                to_account=_money_account(request, "to_account") if kind == "transfer" else None,
                note=str(data.get("note") or "").strip()[:160],
                request_id=_uuid_or_none(data.get("request_id")),
                user=request.user,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.cash_entry", entry, {"kind": kind, "amount": str(data.get("amount"))})
        return Response(JournalEntrySerializer(entry).data, status=201)


def _safe_cell(value):
    """A spreadsheet must not run text that starts like a formula."""
    text = "" if value is None else str(value)
    return f"'{text}" if text[:1] in ("=", "+", "-", "@") else text


def _cashbook_file(data):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="cashbook-{data["from"]}-to-{data["to"]}.csv"'
    response.write("\ufeff")  # so Excel reads the rupee sign and names correctly
    writer = csv.writer(response)
    writer.writerow(["Date", "Time", "Entry", "Account", "Type", "Details", "Received", "Paid", "Balance"])
    for row in data["rows"]:
        writer.writerow(
            [row["date"], row["time"], row["number"], _safe_cell(row["account_name"]), _safe_cell(row["category"])]
            + [_safe_cell(row["memo"]), row["received"], row["paid"], row["balance"]]
        )
    return response


class CashEntryUndoView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"
    permission_action = "Edit"

    def post(self, request, pk):
        entry = JournalEntry.objects.filter(restaurant=request.restaurant, pk=pk).first()
        if entry is None:
            return Response({"detail": "Entry not found"}, status=404)
        try:
            undone = undo_entry(entry, request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.cash_entry_reversed", entry)
        return Response(JournalEntrySerializer(undone).data, status=201)


class MatchView(APIView):
    """Tick lines that appear on the bank, UPI or card statement."""

    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"
    permission_action = "Edit"

    def post(self, request):
        try:
            ids = [uuid.UUID(str(value)) for value in request.data.get("lines") or []]
        except ValueError:
            return Response({"detail": "Choose the lines again"}, status=400)
        count = match_lines(request.restaurant, ids, bool(request.data.get("matched", True)))
        return Response({"updated": count})


class DayClosingSerializer(serializers.ModelSerializer):
    closed_by = serializers.SerializerMethodField()

    class Meta:
        model = DayClosing
        fields = (
            "id",
            "date",
            "opening",
            "received",
            "paid",
            "expected",
            "counted",
            "difference",
            "note",
            "closed_by",
            "created_at",
            "reopened_at",
        )

    def get_closed_by(self, obj):
        user = obj.created_by
        return (user.display_name or user.email or "") if user else ""


class DayClosingViewSet(TenantModelViewSet):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "accounting"
    permission_action = None
    queryset = DayClosing.objects.select_related("created_by")
    serializer_class = DayClosingSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        return super().get_queryset().order_by("-date", "-created_at")[:200] if self.action == "list" else super().get_queryset()

    def filter_queryset(self, queryset):
        return queryset if self.action == "list" else super().filter_queryset(queryset)

    @action(detail=False, methods=["get"])
    def position(self, request):
        """Cash expected in the drawer, before counting it."""
        day = parse_day(request.query_params.get("date"))
        return Response({"date": day, **cash_position(request.restaurant, day)})

    def create(self, request, *args, **kwargs):
        try:
            closing = close_day(
                request.restaurant,
                day=parse_day(request.data.get("date")),
                counted=as_decimal(request.data.get("counted"), "cash count"),
                note=str(request.data.get("note") or "")[:255],
                user=request.user,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.day_closed", closing, {"difference": str(closing.difference)})
        return Response(self.get_serializer(closing).data, status=201)

    @action(detail=True, methods=["post"], permission_action="Approve")
    def reopen(self, request, pk=None):
        closing = self.get_object()
        try:
            reopen_day(closing, user=request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=400)
        log_action(request, "accounting.day_reopened", closing)
        return Response(self.get_serializer(closing).data)
