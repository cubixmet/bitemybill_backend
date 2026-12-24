"""Moves stock for sales.

Stock leaves when an item goes to the kitchen, or when it is paid for if that comes first.
`OrderItem.stock_status` records which lines have been dealt with, so a reprint, a retry or
a payment after the KOT never takes the stock a second time.
"""

from decimal import ROUND_HALF_UP, Decimal

from rest_framework.exceptions import ValidationError

from apps.accounting import books
from apps.inventory.models import InventoryItem, InventoryLedger
from apps.inventory.services import MONEY, QTY, lock_items, post_ledger
from apps.inventory.units import UnitBook
from apps.menu.costing import dish_cost, dish_uses, with_stock_links
from apps.menu.models import MenuItem
from apps.notifications.services import notify
from apps.orders.models import KitchenTicket, Order, OrderItem
from apps.production.services import ensure_output_item

_Type = InventoryLedger.Type
ZERO = Decimal("0")


def _blocks_short_sales(restaurant):
    settings = getattr(restaurant, "settings", None)
    return bool(settings and settings.block_sale_when_short)


def _prepare_output_items(dish):
    """Food prepared ahead needs a stock item, even before its first batch."""
    for part in [dish, *(c.item for c in dish.components.all())]:
        if part.recipe and not part.recipe.cooked_to_order and not part.recipe.output_item_id:
            ensure_output_item(part.recipe)


def _plan(order, lines):
    """Work out what each line uses. A recipe mistake must not stop the sale."""
    dishes = with_stock_links(MenuItem.objects.filter(pk__in={line.menu_item_id for line in lines if line.menu_item_id}))
    dishes = {dish.pk: dish for dish in dishes}
    book = UnitBook()
    plan = []
    for line in lines:
        dish = dishes.get(line.menu_item_id)
        uses = []
        if dish is not None:
            try:
                _prepare_output_items(dish)
                uses = [use for use in dish_uses(dish, line.quantity * line.portion, book) if use.gross > 0]
            except ValueError as exc:
                notify(
                    order.restaurant,
                    "stock_problem",
                    f"Stock not updated for {line.name}",
                    f"{exc}. Correct the recipe, then adjust the stock for order {order.number}.",
                )
        plan.append((line, dish, uses))
    return plan, book


def check_stock(order: Order):
    """When the restaurant asks for it, refuse an order the stock cannot cover."""
    if not _blocks_short_sales(order.restaurant):
        return
    plan, _ = _plan(order, list(order.items.all()))
    needed = {}
    for _, _, uses in plan:
        for use in uses:
            needed[use.item.pk] = needed.get(use.item.pk, Decimal("0")) + use.gross
    short = [
        f"{item.name} ({item.quantity.normalize():f} {item.unit.code} left)"
        for item in InventoryItem.objects.filter(pk__in=needed).select_related("unit").order_by("name")
        if needed[item.pk].quantize(QTY) > item.quantity
    ]
    if short:
        raise ValidationError({"detail": f"Not enough stock: {', '.join(short)}"})


def consume_order_stock(order: Order, user=None):
    """Take out stock for every line not dealt with yet. Call with the order row locked."""
    lines = list(order.items.filter(stock_status=OrderItem.StockStatus.PENDING).order_by("created_at", "id"))
    if not lines:
        return
    allow_negative = not _blocks_short_sales(order.restaurant)
    plan, book = _plan(order, lines)
    lock_items([use.item for _, _, uses in plan for use in uses])
    for line, dish, uses in plan:
        for use in uses:
            common = {
                "restaurant": order.restaurant,
                "item": use.item,
                "user": user,
                "reference": order.number,
                "source": line,
                "allow_negative": allow_negative,
            }
            try:
                if use.usable:
                    post_ledger(
                        entry_type=_Type.SALES_CONSUMPTION,
                        quantity=-use.usable,
                        note=f"Sold {line.quantity.normalize():f} × {line.name}"[:255],
                        **common,
                    )
                if use.waste:
                    post_ledger(
                        entry_type=_Type.WASTE,
                        quantity=-use.waste,
                        note=f"Recipe wastage ({use.waste_note or 'recipe wastage'}) · {line.name}"[:255],
                        waste_kind=InventoryLedger.WasteKind.PROCESS,
                        waste_reason=use.waste_reason,
                        **common,
                    )
            except ValueError as exc:
                raise ValidationError({"detail": str(exc)}) from exc
        # Kept with the sale, so a later price change does not rewrite old profit.
        each = dish_cost(dish, book).amount if dish else None
        line.food_cost = None if each is None else (each * line.quantity * line.portion).quantize(MONEY)
        line.stock_status = OrderItem.StockStatus.DEDUCTED if uses else OrderItem.StockStatus.NOT_TRACKED
        line.save(update_fields=["food_cost", "stock_status", "updated_at"])
    if any(uses for _, _, uses in plan):
        books.post("order_stock", order, user)


# The guest has it.
_HANDED_OVER = (Order.Status.SERVED, Order.Status.PICKED_UP, Order.Status.OUT_FOR_DELIVERY, Order.Status.COMPLETED)


def _cooking_started(order, line):
    """Whether cancelling loses the food. Something sold as it is, like a bottle of water, is never
    cooked, so it goes back on the shelf until the guest has it."""
    stages = KitchenTicket.objects.filter(lines__order_item=line).values_list("stage", flat=True)
    if line.menu_item and line.menu_item.stock_item_id:
        return KitchenTicket.Stage.COMPLETED in stages or order.status in _HANDED_OVER
    not_started = (Order.Status.PENDING, Order.Status.CONFIRMED)
    return any(stage != KitchenTicket.Stage.NEW for stage in stages) or order.status not in not_started


def _taken(lines) -> dict:
    """What each line holds from stock now, after anything already put back: {line id: [movements]}."""
    entries = InventoryLedger.objects.filter(
        source_type="orderitem", source_id__in=[line.pk for line in lines]
    ).select_related("item__unit")
    held = {}
    for entry in entries:
        if entry.entry_type == _Type.WASTE:
            # Food thrown away when the bill was changed is gone. It is not held by the line.
            if entry.waste_kind != InventoryLedger.WasteKind.PROCESS:
                continue
            kind = _Type.WASTE
        else:
            kind = _Type.SALES_CONSUMPTION
        key = (entry.item_id, kind, entry.waste_kind, entry.waste_reason)
        row = held.setdefault(entry.source_id, {}).setdefault(key, {"entry": entry, "quantity": ZERO, "value": ZERO})
        row["quantity"] += entry.quantity
        row["value"] += entry.quantity * (entry.unit_cost or 0)
    return {line: [row for row in rows.values() if row["quantity"]] for line, rows in held.items()}


def _put_back(order, parts, user, why):
    """Undo stock of lines. `parts` is [(line, share, wasted)], where share 1 is the whole line.

    Wasted food does not go back on the shelf. It is moved from sales to wastage.
    """
    held = _taken([line for line, _, _ in parts])
    lock_items([row["entry"].item for rows in held.values() for row in rows])
    for line, share, wasted in parts:
        for row in held.get(line.pk, []):
            entry, quantity = row["entry"], (row["quantity"] * share).quantize(QTY, ROUND_HALF_UP)
            waste = entry.entry_type == _Type.WASTE
            if not quantity or (wasted and waste):
                continue
            common = {
                "restaurant": order.restaurant,
                "item": entry.item,
                "user": user,
                "reference": order.number,
                "unit_cost": row["value"] / row["quantity"],
                "source": line,
                "allow_negative": True,
                "alert": False,
            }
            post_ledger(
                entry_type=_Type.WASTE if waste else _Type.SALE_CANCELLED,
                quantity=-quantity,
                note=f"{why} · {line.name}"[:255],
                waste_kind=entry.waste_kind,
                waste_reason=entry.waste_reason,
                **common,
            )
            if wasted:
                post_ledger(
                    entry_type=_Type.WASTE,
                    quantity=quantity,
                    note=f"{why} after it was cooked · {line.name}"[:255],
                    waste_kind=InventoryLedger.WasteKind.LOSS,
                    waste_reason=InventoryLedger.WasteReason.CANCELLED_ORDER,
                    **common,
                )


def release_order_stock(order: Order, user=None):
    """Undo the stock of a cancelled order. Call before its status changes, with the row locked.

    Not started: everything goes back. Already cooking: the food is gone, so it becomes wastage.
    """
    lines = list(order.items.filter(stock_status=OrderItem.StockStatus.DEDUCTED).select_related("menu_item"))
    parts = [(line, Decimal("1"), _cooking_started(order, line)) for line in lines]
    _put_back(order, parts, user, "Order cancelled")
    for line, _, wasted in parts:
        line.stock_status = OrderItem.StockStatus.WASTED if wasted else OrderItem.StockStatus.RETURNED
        line.save(update_fields=["stock_status", "updated_at"])
    if lines:
        books.post("order_stock", order, user)


def release_part(order: Order, line: OrderItem, quantity: Decimal, *, wasted: bool, user=None):
    """Some or all of one line comes off the bill. Call before the line's quantity changes."""
    if line.stock_status != OrderItem.StockStatus.DEDUCTED:
        return
    _put_back(order, [(line, quantity / line.quantity, wasted)], user, "Bill changed")
    if quantity == line.quantity:
        line.stock_status = OrderItem.StockStatus.WASTED if wasted else OrderItem.StockStatus.RETURNED
    books.post("order_stock", order, user)
