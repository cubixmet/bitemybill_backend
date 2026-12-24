from decimal import Decimal, InvalidOperation

from django.db import transaction

from apps.inventory.models import InventoryItem, InventoryLedger, Unit
from apps.accounting import books
from apps.inventory.services import lock_items, post_ledger, set_item_cost
from apps.inventory.units import UnitBook
from apps.production.models import ProductionBatch, Recipe
from apps.production.usage import recipe_uses, total_cost


def ensure_output_item(recipe: Recipe) -> InventoryItem | None:
    """Return finished-goods inventory item for the recipe, creating one if needed."""
    if recipe.output_item_id:
        return recipe.output_item

    unit = UnitBook().find(recipe.yield_unit)
    if not unit:
        unit = Unit.objects.filter(code="pcs").first() or Unit.objects.first()
    if not unit:
        return None

    # A recipe named after its own ingredient ("Rice" from Rice) still needs its own stock item.
    name = recipe.name
    if recipe.ingredients.filter(inventory_item__name=name).exists():
        name = f"{name[:140]} (prepared)"
    item, _ = InventoryItem.objects.get_or_create(
        restaurant=recipe.restaurant,
        name=name,
        deleted_at=None,
        defaults={
            "category": recipe.category or "Prepared",
            "unit": unit,
            "quantity": Decimal("0"),
            "minimum": Decimal("0"),
            "cost": Decimal("0"),
        },
    )
    recipe.output_item = item
    recipe.save(update_fields=["output_item", "updated_at"])
    return item


def _post_finished_balance_waste(*, batch: ProductionBatch, qty: Decimal, user=None, note=""):
    """Write off leftover finished food against the recipe output inventory item."""
    if qty <= 0:
        return None
    output = ensure_output_item(batch.recipe)
    if not output:
        raise ValueError("No finished-goods inventory item available for balance wastage")
    waste_qty = UnitBook().convert_yield(qty, batch.recipe.yield_unit, output)
    if waste_qty > output.quantity:
        waste_qty = output.quantity
    if waste_qty <= 0:
        return None
    return post_ledger(
        restaurant=batch.restaurant,
        item=output,
        entry_type=InventoryLedger.Type.WASTE,
        quantity=-waste_qty,
        user=user,
        reference=str(batch.id),
        note=note or f"Balance / leftover wastage · {batch.product_name}",
        waste_kind=InventoryLedger.WasteKind.LOSS,
        waste_reason=InventoryLedger.WasteReason.LEFTOVER,
        source=batch,
    )


def _amount(value, label) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite() or number < 0:
        raise ValueError(f"Enter {label} as a number")
    return number


def _lock_batch(batch: ProductionBatch):
    """A double click must not use up the ingredients twice."""
    ProductionBatch.objects.select_for_update(no_key=True).get(pk=batch.pk)
    batch.refresh_from_db()


@transaction.atomic
def complete_batch(batch: ProductionBatch, *, actual=None, wastage=None, user=None):
    """
    Deduct recipe ingredients, stock-in finished goods, then write off leftover balance.

    Ingredient wastage (shell/trim) → WASTE on ingredient items.
    Finished leftover / unsold balance → WASTE on recipe output item.
    """
    _lock_batch(batch)
    if batch.posted:
        return batch
    if batch.status == ProductionBatch.Status.CANCELLED:
        raise ValueError("This batch was cancelled")
    if batch.recipe.cooked_to_order:
        # The recipe changed after the batch was planned. Each sale takes its ingredients now.
        raise ValueError(f"{batch.recipe.name} is made to order now, so a batch would take its ingredients twice")
    if actual is not None:
        batch.actual_qty = _amount(actual, "how much was made")
        if not batch.actual_qty:
            raise ValueError("Enter how much was made. If it was all spoiled, enter the same amount as left over")
    leftover = _amount(batch.wastage_qty if wastage is None else wastage, "what was left over")

    produced = batch.actual_qty or batch.planned_qty
    if leftover > produced:
        leftover = produced
    batch.wastage_qty = leftover

    scale = Decimal("1")
    if batch.recipe.yield_qty:
        scale = produced / batch.recipe.yield_qty

    book = UnitBook()
    uses = recipe_uses(batch.recipe, scale, book)
    output = ensure_output_item(batch.recipe)
    lock_items([use.item for use in uses] + ([output] if output else []))
    for use in uses:
        if use.usable:
            post_ledger(
                restaurant=batch.restaurant,
                item=use.item,
                entry_type=InventoryLedger.Type.PRODUCTION_CONSUMPTION,
                quantity=-use.usable,
                user=user,
                reference=str(batch.id),
                note=f"Production {batch.product_name} · usable",
                source=batch,
            )
        if use.waste:
            post_ledger(
                restaurant=batch.restaurant,
                item=use.item,
                entry_type=InventoryLedger.Type.WASTE,
                quantity=-use.waste,
                user=user,
                reference=str(batch.id),
                note=f"Recipe wastage ({use.waste_note or 'recipe wastage'}) · {batch.product_name}",
                waste_kind=InventoryLedger.WasteKind.PROCESS,
                waste_reason=use.waste_reason,
                source=batch,
            )

    if output and produced > 0:
        in_qty = book.convert_yield(produced, batch.recipe.yield_unit, output)
        cost = total_cost(uses)
        if cost is not None:
            set_item_cost(output, cost / in_qty, user=user, source=batch)
        post_ledger(
            restaurant=batch.restaurant,
            item=output,
            entry_type=InventoryLedger.Type.STOCK_IN,
            quantity=in_qty,
            user=user,
            reference=str(batch.id),
            note=f"Production output · {batch.product_name}",
            source=batch,
        )
        if leftover > 0:
            _post_finished_balance_waste(
                batch=batch,
                qty=leftover,
                user=user,
                note=f"Balance / leftover wastage at complete · {batch.product_name}",
            )

    batch.status = ProductionBatch.Status.COMPLETED
    batch.posted = True
    batch.save()
    books.post("batch", batch, user)
    return batch


@transaction.atomic
def finish_batch(batch: ProductionBatch, *, actual=None, leftover=None, user=None):
    """Complete a batch from the kitchen's form. What is typed as left over waits for approval, like other waste."""
    done = batch.posted
    leftover = _amount(batch.wastage_qty if leftover in (None, "") else leftover, "what was left over")
    complete_batch(batch, actual=actual, wastage=0, user=user)
    if leftover and not done:
        report_balance_waste(batch, quantity=min(leftover, batch.actual_qty or batch.planned_qty), user=user)
    return batch


def report_balance_waste(batch: ProductionBatch, *, quantity, user=None, note="", request_id=None):
    """Leftover food that staff report. It becomes wastage when someone approves it."""
    from apps.inventory.waste import report_waste

    qty = _amount(quantity, "what was left over")
    if batch.status != ProductionBatch.Status.COMPLETED:
        raise ValueError("Complete the batch before recording leftover balance wastage")
    output = ensure_output_item(batch.recipe)
    if not output:
        raise ValueError("No finished-goods inventory item available for balance wastage")
    wanted = UnitBook().convert_yield(qty, batch.recipe.yield_unit, output)
    if wanted > output.quantity:
        raise ValueError(f"Only {output.quantity.normalize():f} {output.unit.code} of {output.name} is left in stock")
    return report_waste(
        restaurant=batch.restaurant,
        item=output,
        quantity=qty,
        unit_code=(batch.recipe.yield_unit or output.unit.code)[:16],
        stock_quantity=wanted,
        waste_kind=InventoryLedger.WasteKind.LOSS,
        waste_reason=InventoryLedger.WasteReason.LEFTOVER,
        user=user,
        note=str(note)[:255],
        batch=batch,
        request_id=request_id,
    )


@transaction.atomic
def record_balance_waste(batch: ProductionBatch, *, quantity: Decimal, user=None, note=""):
    """
    After service: leftover finished food still on hand becomes wastage.
    Deducts from recipe output inventory and accumulates on batch.wastage_qty. Returns the stock movement.
    """
    qty = _amount(quantity, "what was left over")
    if qty <= 0:
        raise ValueError("Balance wastage quantity must be greater than zero")
    _lock_batch(batch)
    if batch.status != ProductionBatch.Status.COMPLETED:
        raise ValueError("Complete the batch before recording leftover balance wastage")
    output = ensure_output_item(batch.recipe)
    if output:
        # The batch must say what really left stock, so no more than is on hand can be written off.
        lock_items([output])
        output.refresh_from_db(fields=["quantity"])
        wanted = UnitBook().convert_yield(qty, batch.recipe.yield_unit, output)
        if wanted > output.quantity > 0:
            left = f"{output.quantity.normalize():f} {output.unit.code}"
            raise ValueError(f"Only {left} of {output.name} is left in stock")

    entry = _post_finished_balance_waste(
        batch=batch,
        qty=qty,
        user=user,
        note=note or f"Balance / leftover wastage · {batch.product_name}",
    )
    if entry is None:
        raise ValueError("No finished stock available to write off")
    batch.wastage_qty = Decimal(batch.wastage_qty or 0) + qty
    if note:
        batch.note = (batch.note + " · " if batch.note else "") + note
    batch.save(update_fields=["wastage_qty", "note", "updated_at"])
    books.post("batch", batch, user)
    return entry
