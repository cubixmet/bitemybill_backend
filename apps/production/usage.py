"""What a recipe takes out of stock, and what that costs."""

from dataclasses import dataclass
from decimal import Decimal

from apps.inventory.models import InventoryItem, InventoryLedger
from apps.inventory.units import UnitBook


@dataclass
class Use:
    item: InventoryItem
    usable: Decimal  # in the item's stock unit
    waste: Decimal = Decimal("0")
    waste_note: str = ""
    # Cost of one stock unit. None means nobody has entered it yet, which is not the same as free.
    unit_cost: Decimal | None = None

    @property
    def gross(self):
        return self.usable + self.waste

    @property
    def cost(self):
        return None if self.unit_cost is None else self.gross * self.unit_cost

    @property
    def waste_reason(self):
        label = self.waste_note.lower()
        reasons = InventoryLedger.WasteReason
        for reason in (reasons.PEEL, reasons.SHELL, reasons.TRIMMING, reasons.BONE, reasons.DRIP):
            if reason.value in label:
                return reason
        return reasons.OTHER_PROCESS


def known_cost(item):
    return item.cost if item.cost and item.cost > 0 else None


def recipe_uses(recipe, scale=Decimal("1"), book=None) -> list[Use]:
    """Ingredients for `scale` × one full recipe. Raises ValueError when a unit cannot be converted."""
    book = book or UnitBook()
    uses = []
    for ing in recipe.ingredients.all():
        item = ing.inventory_item
        factor = book.factor(ing.unit_code, item) * scale
        waste = min(ing.resolved_wastage(), ing.quantity)
        uses.append(
            Use(
                item=item,
                usable=(ing.quantity - waste) * factor,
                waste=waste * factor,
                waste_note=ing.wastage_note or "",
                unit_cost=known_cost(item),
            )
        )
    return uses


def total_cost(uses):
    """Sum of the costs, or None if any of them is unknown."""
    costs = [use.cost for use in uses]
    return None if not costs or None in costs else sum(costs)
