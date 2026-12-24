"""Tax on a bill. The shop's settings and each dish decide the rate, nothing else does."""

from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal("0")
PAISA = Decimal("0.01")


def line_amount(line) -> Decimal:
    """What one line of a bill comes to, to the paisa: 0.125 kg at ₹333 is ₹41.63."""
    each = line.unit_price + sum((extra.price for extra in line.modifiers.all()), ZERO)
    return (each * line.quantity).quantize(PAISA, ROUND_HALF_UP)


def shop_rate(restaurant) -> Decimal:
    settings = getattr(restaurant, "settings", None)
    return settings.tax_rate if settings and settings.tax_enabled else ZERO


def dish_rate(dish, restaurant) -> Decimal:
    """A dish may have its own rate. A shop without GST charges none at all."""
    settings = getattr(restaurant, "settings", None)
    if not settings or not settings.tax_enabled:
        return ZERO
    return settings.tax_rate if dish.tax_rate is None else dish.tax_rate


def tax_breakdown(lines, discount, inclusive) -> list[dict]:
    """Split a bill by tax rate. `lines` is [(rate, amount)].

    The discount is shared in proportion, and the last group takes the odd paise, so the
    parts always add up to the bill.
    """
    groups = {}
    for rate, amount in lines:
        groups[rate] = groups.get(rate, ZERO) + amount
    subtotal = sum(groups.values(), ZERO)
    if subtotal <= 0:
        return []
    to_tax = max(subtotal - discount, ZERO)
    left, rows = to_tax, []
    ordered = sorted(groups.items())
    for index, (rate, amount) in enumerate(ordered):
        last = index == len(ordered) - 1
        share = left if last else (to_tax * amount / subtotal).quantize(PAISA, ROUND_HALF_UP)
        left -= share
        # Multiply before dividing, so an exact half paisa is not lost.
        tax = (share * rate / (100 + rate if inclusive else 100)).quantize(PAISA, ROUND_HALF_UP)
        rows.append({"rate": rate, "taxable": share - tax if inclusive else share, "tax": tax})
    return rows


def share_discount(amounts, discount) -> list[Decimal]:
    """Each line's part of a bill's discount, by its price: ₹6 off ₹10 tea and ₹50 porotta is ₹1 and ₹5.

    Rounding the running total, not each part, keeps the sum exact and no part below zero.
    """
    total = sum(amounts, ZERO)
    discount = min(discount, total)
    if total <= 0 or discount <= 0:
        return [ZERO for _ in amounts]
    shares, so_far, given = [], ZERO, ZERO
    for amount in amounts:
        so_far += amount
        upto = (discount * so_far / total).quantize(PAISA, ROUND_HALF_UP)
        shares.append(upto - given)
        given = upto
    return shares


def public_tax_settings(restaurant) -> dict:
    """What a menu or checkout screen needs to show the right total."""
    settings = getattr(restaurant, "settings", None)
    return {
        "tax_enabled": bool(settings and settings.tax_enabled),
        "tax_name": settings.tax_name if settings else "GST",
        "tax_rate": shop_rate(restaurant),
        "tax_inclusive": bool(settings and settings.tax_inclusive),
    }
