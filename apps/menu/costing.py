"""What one dish takes out of stock, what it costs, and how many can be made."""

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from django.db.models import Prefetch

from apps.inventory.units import UnitBook
from apps.production.usage import Use, known_cost, recipe_uses, total_cost

_LINKS = ("recipe__output_item__unit", "stock_item__unit")
_NESTED = (
    "recipe__ingredients__inventory_item__unit",
    "recipe__ingredients__inventory_item__packs",
    "recipe__output_item__packs",
    "stock_item__packs",
)


def with_stock_links(queryset):
    """Load everything costing needs in a fixed number of queries."""
    from apps.menu.models import ComboComponent, MenuItem

    parts = MenuItem.objects.select_related(*_LINKS).prefetch_related(*_NESTED)
    return queryset.select_related(*_LINKS).prefetch_related(
        *_NESTED,
        Prefetch(
            "components",
            queryset=ComboComponent.objects.prefetch_related(Prefetch("item", queryset=parts)),
        ),
    )


def dish_uses(dish, quantity=Decimal("1"), book=None) -> list[Use]:
    """Stock used by `quantity` of a dish. Empty when the dish is not linked to stock.

    Raises ValueError when a unit cannot be converted.
    """
    book = book or UnitBook()
    if dish.is_combo:
        # Only the parts are stocked. The combo itself never is, so nothing is taken twice.
        return [
            use for part in dish.components.all() for use in dish_uses(part.item, quantity * part.quantity, book)
        ]
    if dish.stock_item_id:
        item = dish.stock_item
        usable = book.convert(quantity * dish.stock_qty, dish.stock_unit, item)
        return [Use(item=item, usable=usable, unit_cost=known_cost(item))]
    recipe = dish.recipe
    if recipe is None:
        return []
    portion = quantity * dish.recipe_portion
    if recipe.cooked_to_order:
        return recipe_uses(recipe, portion / recipe.yield_qty, book)
    ready = recipe.output_item
    if ready is None:
        return []
    usable = book.convert_yield(portion, recipe.yield_unit, ready)
    return [Use(item=ready, usable=usable, unit_cost=known_cost(ready))]


@dataclass
class DishCost:
    amount: Decimal | None  # for one dish; None when it is not known
    source: str  # recipe, stock, combo, manual or missing
    can_make: int | None = None  # None when the dish is not linked to stock


def _calculated(dish, book):
    if dish.recipe_id and not dish.is_combo and not dish.stock_item_id and not dish.recipe.cooked_to_order:
        # Prepared ahead: use the last batch's cost, or the recipe's until a batch is made.
        uses = dish_uses(dish, book=book)
        cost = total_cost(uses)
        if cost is None and dish.recipe.ingredient_cost(book) is not None:
            cost = dish.recipe.ingredient_cost(book) / dish.recipe.yield_qty * dish.recipe_portion
        return cost
    return total_cost(dish_uses(dish, book=book))


def dish_cost(dish, book=None) -> DishCost:
    book = book or UnitBook()
    try:
        if dish.is_combo:
            parts = [(part, dish_cost(part.item, book)) for part in dish.components.all()]
            amounts = [None if cost.amount is None else cost.amount * part.quantity for part, cost in parts]
            amount, source = (None if not amounts or None in amounts else sum(amounts)), "combo"
        else:
            amount, source = _calculated(dish, book), "stock" if dish.stock_item_id else "recipe"
        uses = dish_uses(dish, book=book)
    except ValueError:
        amount, source, uses = None, "recipe", []
    if amount is None:
        amount, source = (dish.cost, "manual") if dish.cost > 0 else (None, "missing")
    needed = {}
    for use in uses:
        _, total = needed.get(use.item.pk, (None, Decimal("0")))
        needed[use.item.pk] = (use.item, total + use.gross)
    makes = [(item.quantity / total).to_integral_value(ROUND_FLOOR) for item, total in needed.values() if total > 0]
    return DishCost(
        amount=None if amount is None else amount.quantize(Decimal("0.01")),
        source=source,
        can_make=max(int(min(makes)), 0) if makes else None,
    )
