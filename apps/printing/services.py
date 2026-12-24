"""Make print jobs, hand them to the print helper and keep track of what came out.

Every paper has a key, so a double tap, a retry or two devices at once make one print.
Printing again is always a choice, and the paper then says that it is a copy.
"""

import hashlib
import logging
import secrets
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.utils import timezone

from apps.menu.models import MenuItem
from apps.notifications.services import notify
from apps.printing import documents
from apps.printing.models import Printer, PrintHelper, PrintJob

log = logging.getLogger(__name__)
Kind, Status = PrintJob.Kind, PrintJob.Status

# A ticket that comes out much later would be cooked a second time.
TOO_OLD = timedelta(minutes=15)
NO_ANSWER = timedelta(seconds=90)


# ---- choosing printers ------------------------------------------------------------------------


def printers_for(restaurant, purpose) -> list[Printer]:
    printers = Printer.objects.filter(restaurant=restaurant, purpose=purpose, is_active=True)
    return list(printers.select_related("helper").prefetch_related("items", "categories"))


def _claims(lines, printers) -> list[set]:
    """For each line, the printers it was given to. The closest rule wins: the dish, its category, its station.

    So a dish that has a printer of its own does not come out on its category's printer as well.
    """
    rules = [
        ({row.pk for row in printer.items.all()}, {row.pk for row in printer.categories.all()}, set(printer.stations))
        for printer in printers
    ]
    dishes = MenuItem.objects.prefetch_related("categories").in_bulk({_dish(line) for line in lines} - {None})
    claims = []
    for line in lines:
        dish = dishes.get(_dish(line))
        main = {dish.category_id} if dish and dish.category_id else set()
        others = {category.pk for category in dish.categories.all()} - main if dish else set()
        chosen = set()
        for which, mine in ((0, {dish.pk} if dish else set()), (1, main), (1, others), (2, {line.station})):
            chosen = {index for index, rule in enumerate(rules) if rule[which] & mine}
            if chosen:
                break
        claims.append(chosen)
    return claims


def _dish(line):
    # Tickets from before parts had their own dish point to the bill line.
    return line.menu_item_id or (line.order_item.menu_item_id if line.order_item_id else None)


def share_lines(lines, printers) -> list[tuple[Printer | None, list]]:
    """Which lines go to which kitchen printer. A dish that no printer covers still gets printed."""
    lines = list(lines)
    if not printers:
        return [(None, lines)]
    claims = _claims(lines, printers)
    everything = {index for index, printer in enumerate(printers) if printer.prints_everything}
    shares = []
    for index, printer in enumerate(printers):
        mine = [
            line
            for line, claimed in zip(lines, claims)
            if index in everything or index in claimed or (not everything and index == 0 and not claimed)
        ]
        if mine:
            shares.append((printer, mine))
    return shares


# ---- making jobs ------------------------------------------------------------------------------


def _make(restaurant, kind, printer, key, build, *, again=False, request_id=None, user=None, **about):
    """Returns (job, made). `build(copy_number)` gives the document.

    `request_id` is new for each click, so a click that is sent twice makes one copy.
    """
    mine = PrintJob.objects.filter(restaurant=restaurant)
    copy_key = f"{key}:copy:{request_id or secrets.token_hex(6)}"
    if found := mine.filter(key=copy_key).first():
        return found, False
    first = mine.filter(key=key).first()
    if first and not again:
        # Nothing came out the first time, so this is not a copy.
        if first.status == Status.FAILED:
            return retry(first), True
        return first, False
    copies = 0
    if first:
        copies = mine.filter(Q(key=key) | Q(key__startswith=f"{key}:copy:")).aggregate(n=Max("copy_number"))["n"]
    document = build(copies + 1)
    by_window = printer is None or not printer.needs_helper
    try:
        with transaction.atomic():
            job = PrintJob.objects.create(
                restaurant=restaurant,
                created_by=user,
                kind=kind,
                status=Status.SHOWN if by_window else Status.WAITING,
                printer=printer,
                printer_name=printer.name if printer else "",
                title=document["title"],
                document=document,
                key=copy_key if copies else key,
                copy_number=copies + 1,
                finished_at=timezone.now() if by_window else None,
                **about,
            )
    except IntegrityError:
        # Someone else asked for the same paper at the same moment.
        return mine.get(key=copy_key if copies else key), False
    return job, True


def _chosen(restaurant, purpose, printer, auto):
    printers = [printer] if printer else printers_for(restaurant, purpose)
    if auto:
        return [p for p in printers if p.auto_print]
    return printers or [None]


def print_ticket(ticket, *, printer=None, auto=False, again=False, request_id=None, user=None) -> list:
    """Print a kitchen ticket on each kitchen printer that cooks part of it. Returns [(job, made)]."""
    order, restaurant = ticket.order, ticket.restaurant
    chosen = _chosen(restaurant, Printer.Purpose.KITCHEN, printer, auto)
    if not chosen:
        return []
    lines = list(ticket.lines.select_related("order_item").order_by("created_at"))
    cancelled = order.status == order.Status.CANCELLED
    made = []
    # The share is worked out over every printer, so each dish lands on the same one each time.
    every = [None] if chosen == [None] else printers_for(restaurant, Printer.Purpose.KITCHEN)
    shares = share_lines(lines, [] if every == [None] else every)
    if printer and printer not in [p for p, _ in shares]:
        shares.append((printer, lines))
    for target, mine in shares:
        if target not in chosen:
            continue
        made.append(
            _make(
                restaurant,
                Kind.KOT,
                target,
                f"kot:{ticket.pk}:{target.pk if target else 'window'}",
                lambda copy, mine=mine, target=target: documents.kitchen_ticket(
                    ticket, mine, copy_number=copy, cancelled=cancelled, large=bool(target and target.large_text)
                ),
                again=again,
                request_id=request_id,
                user=user,
                order=order,
                ticket=ticket,
            )
        )
    return made


def print_bill(order, *, printer=None, auto=False, again=False, request_id=None, user=None) -> list:
    """Print a bill. A bill that changed, or was paid since, is a new paper and not a copy."""
    chosen = _chosen(order.restaurant, Printer.Purpose.BILL, printer, auto)
    # One bill is enough. With several bill printers, the first is the usual one.
    made = []
    for target in chosen if auto else chosen[:1]:
        state = f"{order.total}:{order.amount_paid}:{order.status == order.Status.CANCELLED}"
        key = f"bill:{order.pk}:{target.pk if target else 'window'}:{state}"
        made.append(
            _make(
                order.restaurant,
                Kind.BILL,
                target,
                key,
                lambda copy: documents.bill(order, copy_number=copy),
                again=again,
                request_id=request_id,
                user=user,
                order=order,
            )
        )
    return made


def print_purchase(purchase, *, request_id=None, user=None) -> list:
    """Purchases go to the print window of the device. Each click is a print of its own."""
    key = f"purchase:{purchase.pk}:{request_id or secrets.token_hex(6)}"
    build = lambda copy: documents.purchase_bill(purchase)  # noqa: E731
    return [_make(purchase.restaurant, Kind.PURCHASE, None, key, build, user=user, purchase=purchase)]


def print_test(printer, *, user=None):
    key = f"test:{printer.pk}:{secrets.token_hex(6)}"
    return _make(printer.restaurant, Kind.TEST, printer, key, lambda copy: documents.test_page(printer), user=user)[0]


# ---- from the rest of the app -----------------------------------------------------------------


def _later(work):
    """After the sale is saved. A printing fault must never undo or stop it."""

    def run():
        try:
            work()
        except Exception:
            log.exception("Could not make a print job")

    transaction.on_commit(run, robust=True)


def ticket_sent(ticket, user=None):
    _later(lambda: _only_helpers(print_ticket, ticket, Printer.Purpose.KITCHEN, user))


def bill_paid(order, user=None):
    _later(lambda: _only_helpers(print_bill, order, Printer.Purpose.BILL, user))


def _only_helpers(make, what, purpose, user):
    """The server starts these prints. A print window opens only on the device that asks for one."""
    for printer in printers_for(what.restaurant, purpose):
        if printer.auto_print and printer.needs_helper:
            make(what, printer=printer, auto=True, user=user)


def order_cancelled(order, user=None):
    """Stop tickets that did not come out yet, and tell the cooks about the ones that did."""

    def work():
        tickets = PrintJob.objects.filter(order=order, kind=Kind.KOT).select_related("printer", "ticket__order")
        tickets.filter(status=Status.WAITING).update(status=Status.CANCELLED, finished_at=timezone.now())
        printed = tickets.filter(status__in=(Status.DONE, Status.PRINTING), copy_number=1, printer__isnull=False)
        for job in printed:
            lines = list(job.ticket.lines.select_related("order_item").order_by("created_at"))
            every = printers_for(order.restaurant, Printer.Purpose.KITCHEN)
            mine = dict(share_lines(lines, every)).get(job.printer, lines)
            _make(
                order.restaurant,
                Kind.KOT,
                job.printer,
                f"{job.key}:cancelled",
                lambda copy, job=job, mine=mine: documents.kitchen_ticket(job.ticket, mine, cancelled=True, large=job.printer.large_text),
                user=user,
                order=order,
                ticket=job.ticket,
            )

    _later(work)


def dishes_stopped(ticket, lines, edit, user=None):
    """Dishes were taken off a bill. Tell the cooks, if their ticket was printed."""

    def work():
        every = printers_for(ticket.restaurant, Printer.Purpose.KITCHEN)
        seen = set(
            PrintJob.objects.filter(ticket=ticket, kind=Kind.KOT, status__in=(Status.DONE, Status.PRINTING, Status.WAITING))
            .values_list("printer_id", flat=True)
        )
        for printer, mine in share_lines(lines, every):
            if printer is None or printer.pk not in seen:
                continue
            _make(
                ticket.restaurant,
                Kind.KOT,
                printer,
                f"kot:{ticket.pk}:{printer.pk}:edit:{edit.pk}",
                lambda copy, mine=mine, printer=printer: documents.kitchen_ticket(
                    ticket, mine, cancelled=True, large=printer.large_text
                ),
                user=user,
                order=ticket.order,
                ticket=ticket,
            )

    _later(work)


# ---- the print helper -------------------------------------------------------------------------


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_helper(restaurant, name, user=None) -> tuple[PrintHelper, str]:
    """The key is shown once. Only its hash is kept."""
    key = secrets.token_urlsafe(32)
    helper = PrintHelper.objects.create(restaurant=restaurant, name=name, key_hash=hash_key(key), created_by=user)
    return helper, key


def next_job(helper) -> PrintJob | None:
    """Give the oldest waiting job to this helper, and to no other."""
    now = timezone.now()
    with transaction.atomic():
        job = (
            PrintJob.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(restaurant=helper.restaurant_id, status=Status.WAITING, created_at__gt=now - TOO_OLD, printer__is_active=True)
            .filter(Q(printer__helper=helper) | Q(printer__helper=None, printer__connection=Printer.Connection.NETWORK))
            .select_related("printer")
            .order_by("created_at")
            .first()
        )
        if job is None:
            return None
        job.status, job.claimed_by, job.claimed_at = Status.PRINTING, helper, now
        job.attempts += 1
        job.save(update_fields=["status", "claimed_by", "claimed_at", "attempts", "updated_at"])
    return job


def finish(job, *, ok: bool, error=""):
    """What the helper says happened. A late answer about a job that was given up still counts."""
    if job.status not in (Status.PRINTING, Status.FAILED):
        return
    if ok:
        job.status, job.error, job.finished_at = Status.DONE, "", timezone.now()
        job.save(update_fields=["status", "error", "finished_at", "updated_at"])
    elif job.status == Status.PRINTING:
        _fail(job, error or "The printer did not answer")


def _fail(job, error):
    job.status, job.error, job.finished_at = Status.FAILED, error[:255], timezone.now()
    job.save(update_fields=["status", "error", "finished_at", "updated_at"])
    if job.kind != Kind.TEST:
        notify(
            job.restaurant,
            "print_failed",
            f"{job.title} did not print",
            f"{job.printer_name}: {job.error}",
            key=f"print:{job.pk}:{job.attempts}",
        )


def retry(job) -> PrintJob:
    """Try a failed print again. It is the same paper, so it is not marked as a copy."""
    changed = PrintJob.objects.filter(pk=job.pk, status=Status.FAILED).update(
        status=Status.WAITING, error="", claimed_by=None, claimed_at=None, finished_at=None, created_at=timezone.now()
    )
    if not changed:
        raise ValueError("Only a print that failed can be tried again")
    job.refresh_from_db()
    return job


def give_up_on_old() -> int:
    """Jobs that nothing answered for. They are never printed by themselves later, so nothing is cooked twice."""
    now = timezone.now()
    stuck = PrintJob.objects.filter(
        Q(status=Status.PRINTING, claimed_at__lt=now - NO_ANSWER) | Q(status=Status.WAITING, created_at__lt=now - TOO_OLD)
    ).select_related("restaurant")
    count = 0
    for job in stuck:
        if job.status == Status.PRINTING:
            _fail(job, "The print helper stopped before it answered. Look at the paper before you print again.")
        else:
            _fail(job, "The print helper was not running")
        count += 1
    return count
