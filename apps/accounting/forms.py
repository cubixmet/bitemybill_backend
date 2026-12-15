"""The parts that every form for paying or receiving money shares."""

from datetime import date
from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers

from apps.accounting import books
from apps.accounting.models import Account

MONEY_FIELDS = ("id", "amount", "method", "paid_on", "reference", "note", "created_at")


class MoneyForm(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    method = serializers.CharField(required=False, allow_blank=True, max_length=40)
    account = serializers.PrimaryKeyRelatedField(queryset=Account.objects.all(), required=False, allow_null=True)
    paid_on = serializers.DateField(required=False, allow_null=True)
    reference = serializers.CharField(required=False, allow_blank=True, max_length=80)
    note = serializers.CharField(required=False, allow_blank=True, max_length=255)
    request_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_paid_on(self, day):
        if day and day > timezone.localdate():
            raise serializers.ValidationError("The date cannot be in the future")
        return day


def read_form(form, request) -> dict:
    data = form(data=request.data)
    data.is_valid(raise_exception=True)
    return dict(data.validated_data)


def read_request_id(request):
    return serializers.UUIDField(allow_null=True).run_validation(request.data.get("request_id") or None)


def money_fields(restaurant, data, user) -> dict:
    """The fields for a new payment record."""
    method = (data.get("method") or "").strip() or "Cash"
    return {
        "restaurant": restaurant,
        "created_by": user,
        "method": method,
        "account": books.payment_account(restaurant, method, data.get("account")),
        "paid_on": data.get("paid_on") or timezone.localdate(),
        "reference": data.get("reference") or "",
        "note": data.get("note") or "",
        "request_id": data.get("request_id"),
    }


def already_saved(model, restaurant, request_id, **belongs_to):
    """The record an earlier copy of this form made. Call with the parent row locked."""
    if not request_id:
        return None
    earlier = model.objects.filter(restaurant=restaurant, request_id=request_id).first()
    if earlier and any(getattr(earlier, name) != value for name, value in belongs_to.items()):
        raise ValueError("This payment was already recorded somewhere else")
    return earlier


def period(params, *, days=30) -> tuple[date, date]:
    """Read ?from&to."""
    try:
        end = date.fromisoformat(params.get("to") or timezone.localdate().isoformat())
        start = date.fromisoformat(params["from"]) if params.get("from") else end - timezone.timedelta(days=days - 1)
    except ValueError as exc:
        raise serializers.ValidationError({"detail": "Enter dates as YYYY-MM-DD"}) from exc
    if start > end:
        raise serializers.ValidationError({"detail": "The start date is after the end date"})
    return start, end


def statement(rows, start, end) -> dict:
    """Turn dated rows into an account with a running balance.

    Each row is {"date", "time", "text", "added", "taken", ...}. Added raises what is owed.
    """
    rows = sorted(rows, key=lambda row: (row["date"], row["time"]))
    balance = sum((r["added"] - r["taken"] for r in rows if r["date"] < start), Decimal("0"))
    opening, shown = balance, []
    for row in rows:
        if start <= row["date"] <= end:
            balance += row["added"] - row["taken"]
            shown.append({**row, "balance": balance})
    return {
        "from": start,
        "to": end,
        "opening": opening,
        "added": sum((r["added"] for r in shown), Decimal("0")),
        "taken": sum((r["taken"] for r in shown), Decimal("0")),
        "closing": balance,
        "rows": shown,
    }


def row(day, time, text, *, added=0, taken=0, **extra) -> dict:
    return {"date": day, "time": time, "text": text, "added": Decimal(added), "taken": Decimal(taken), **extra}
