"""Waste that staff report, and somebody else approves. Stock moves only on approval."""

from decimal import ROUND_HALF_UP, Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.inventory.models import WasteEntry
from apps.inventory.services import QTY, record_waste, waste_meta
from apps.inventory.units import UnitBook
from apps.notifications.services import notify

Status = WasteEntry.Status


def report_waste(*, restaurant, item, quantity, unit_code="", stock_quantity=None, waste_kind, waste_reason, user, request_id=None, **about):
    """Save an entry that waits for approval. The same form sent twice is one entry."""
    if quantity <= 0:
        raise ValueError("Wastage quantity must be greater than zero")
    waste_kind, waste_reason = waste_meta(waste_kind, waste_reason, about.get("note") or "")
    if stock_quantity is None:
        stock_quantity = UnitBook().convert(quantity, unit_code, item)
    stock_quantity = Decimal(stock_quantity).quantize(QTY, ROUND_HALF_UP)
    if not stock_quantity:
        raise ValueError("That quantity is too small to record")
    earlier = WasteEntry.objects.filter(restaurant=restaurant, request_id=request_id).first() if request_id else None
    if earlier:
        return earlier
    if stock_quantity > item.quantity:
        raise ValueError(f"Only {item.quantity.normalize():f} {item.unit.code} of {item.name} is in stock")
    try:
        with transaction.atomic():
            entry = WasteEntry.objects.create(
                restaurant=restaurant,
                created_by=user,
                item=item,
                quantity=quantity,
                unit_code=unit_code or item.unit.code,
                stock_quantity=stock_quantity,
                waste_kind=waste_kind,
                waste_reason=waste_reason,
                request_id=request_id,
                **about,
            )
    except IntegrityError:
        return WasteEntry.objects.get(restaurant=restaurant, request_id=request_id)
    notify(
        restaurant,
        "waste_waiting",
        f"Waste to approve: {quantity.normalize():f} {entry.unit_code} of {item.name}",
        f"{entry.get_waste_reason_display()} · reported by {user.name if user else 'staff'}",
        key=f"waste:{entry.pk}",
    )
    return entry


def may_decide(entry, user, membership) -> bool:
    """Someone else has to look at it. Only the owner, who answers to nobody, may approve their own."""
    if membership is None:
        return True
    if not membership.has_permission("inventory", "Approve"):
        return False
    return membership.role.is_owner or entry.created_by_id != user.pk


def _hold(entry):
    """Two managers may press at once. The second sees what the first decided."""
    WasteEntry.objects.select_for_update(of=("self",)).get(pk=entry.pk)
    entry.refresh_from_db(fields=["status"])
    if entry.status != Status.PENDING:
        raise ValueError(f"This entry was already {entry.get_status_display().lower()}")


def _decide(entry, status, user, note):
    entry.status, entry.decided_by, entry.decided_at, entry.decision_note = status, user, timezone.now(), note.strip()[:255]
    entry.save(update_fields=["status", "decided_by", "decided_at", "decision_note", "movement", "updated_at"])
    return entry


@transaction.atomic
def approve_waste(entry, *, user, note=""):
    _hold(entry)
    if entry.batch_id:
        from apps.production.services import record_balance_waste

        entry.movement = record_balance_waste(entry.batch, quantity=entry.quantity, user=entry.created_by, note=entry.note)
    else:
        entry.movement = record_waste(
            restaurant=entry.restaurant,
            item=entry.item,
            quantity=entry.stock_quantity,
            waste_kind=entry.waste_kind,
            waste_reason=entry.waste_reason,
            user=entry.created_by,
            note=entry.note,
            reference=entry.reference,
            occurred_on=entry.occurred_on,
            responsible=entry.responsible,
        )
    return _decide(entry, Status.APPROVED, user, note)


@transaction.atomic
def reject_waste(entry, *, user, note=""):
    if not note.strip():
        raise ValueError("Say why this entry is rejected")
    _hold(entry)
    return _decide(entry, Status.REJECTED, user, note)
