"""Turning one unit into another, and refusing when it makes no sense."""

from decimal import Decimal

from apps.inventory.models import Unit

# What people type on recipes and bills, matched to the unit code.
ALIASES = {
    "kgs": "kg", "kilo": "kg", "kilos": "kg",
    "gm": "g", "gms": "g", "gr": "g",
    "ltr": "l", "ltrs": "l", "lt": "l", "liter": "l", "liters": "l",
    "mls": "ml", "milliliter": "ml", "milliliters": "ml",
    "pc": "pcs", "piece": "pcs", "nos": "pcs", "no": "pcs", "unit": "pcs", "units": "pcs",
}


class UnitBook:
    """Loads the shared units once, so converting many lines costs one query."""

    def __init__(self):
        self._units = None

    def find(self, text):
        if self._units is None:
            self._units = {}
            for unit in Unit.objects.order_by("-created_at"):
                name = unit.name.lower()
                self._units.setdefault(name, unit)
                self._units.setdefault(f"{name}s", unit)
            for unit in Unit.objects.all():
                self._units[unit.code.lower()] = unit
        key = (text or "").strip().lower()
        return self._units.get(key) or self._units.get(ALIASES.get(key, ""))

    def factor(self, code, item) -> Decimal:
        """How much of the item's stock unit is in one `code`."""
        key = (code or "").strip().lower()
        own = item.unit
        if not key or key == own.code.lower():
            return Decimal("1")
        # An item's own pack ("1 bag = 25 kg") wins over a shared unit with the same name.
        for pack in item.packs.all():
            if pack.code.lower() == key:
                return pack.factor
        unit = self.find(key)
        if unit is None:
            raise ValueError(f'"{code}" is not a known unit for {item.name}')
        if unit.pk == own.pk:
            return Decimal("1")
        if unit.kind != own.kind or not own.to_base:
            raise ValueError(f"{item.name} is kept in {own.code}, which cannot be converted from {unit.code}")
        return unit.to_base / own.to_base

    def convert(self, qty, code, item) -> Decimal:
        return Decimal(qty) * self.factor(code, item)

    def convert_yield(self, qty, code, item) -> Decimal:
        """Like convert, but a dish word such as "Porottas" or "Portions" counts as pieces."""
        if item.unit.kind == "count" and self.find(code) is None and not any(
            p.code.lower() == (code or "").strip().lower() for p in item.packs.all()
        ):
            return Decimal(qty)
        return self.convert(qty, code, item)


def convert(qty, code, item, book=None) -> Decimal:
    return (book or UnitBook()).convert(qty, code, item)
