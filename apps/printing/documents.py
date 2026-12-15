"""What each paper says. One list of rows, drawn as a web page here and as dots by the print helper."""

from decimal import Decimal
from html import escape

from django.utils import timezone

ZERO = Decimal("0")


def money(value) -> str:
    return f"{Decimal(value or 0):,.2f}"


def number(value) -> str:
    return f"{Decimal(value or 0).normalize():f}"


def moment(value) -> str:
    return f"{timezone.localtime(value):%d %b %Y, %I:%M %p}"


def text(value, *, align="left", size=1, bold=False):
    return {"t": "text", "text": str(value), "align": align, "size": size, "bold": bold}


def pair(left, right, *, bold=False, size=1):
    return {"t": "pair", "left": str(left), "right": str(right), "bold": bold, "size": size}


RULE = {"t": "rule"}
GAP = {"t": "gap"}


def _where(order) -> str:
    if order.table:
        return f"Table {order.table.code}"
    return order.get_order_type_display()


def _shop(restaurant, gstin=True) -> list:
    rows = [text(restaurant.name, align="center", size=1.5, bold=True)]
    rows += [text(value, align="center") for value in (restaurant.address, restaurant.phone) if value]
    settings = getattr(restaurant, "settings", None)
    if gstin and settings and settings.gstin:
        rows.append(text(f"GSTIN {settings.gstin}", align="center"))
    return rows


def kitchen_ticket(ticket, lines, *, copy_number=1, cancelled=False, large=False) -> dict:
    order = ticket.order
    big = 1.8 if large else 1.4
    rows = []
    if cancelled:
        rows += [text("CANCELLED", align="center", size=2, bold=True), text("Do not prepare this", align="center", bold=True)]
    elif copy_number > 1:
        rows.append(text(f"REPRINT {copy_number} · may be cooked already", align="center", bold=True))
    rows += [
        text(_where(order), align="center", size=2, bold=True),
        pair(order.number, moment(ticket.created_at)),
    ]
    if order.customer_name:
        rows.append(text(order.customer_name))
    rows.append(RULE)
    for line in lines:
        rows.append(pair(f"{number(line.quantity)} × {line.name}", "", bold=True, size=big))
        if line.instructions:
            rows.append(text(f"   → {line.instructions}", size=1.15 if large else 1))
    if ticket.note:
        rows += [RULE, text(f"Note: {ticket.note}", bold=True)]
    stations = sorted({line.station for line in lines if line.station})
    if stations:
        rows += [RULE, text(", ".join(stations), align="center")]
    return {"title": f"KOT {order.number}", "rows": rows}


def _tax_rows(order) -> list:
    settings = getattr(order.restaurant, "settings", None)
    name = (settings.tax_name if settings else "") or "Tax"
    prefix = "Includes " if order.tax_inclusive else ""
    rows = []
    for line in order.tax_lines:
        tax, rate = Decimal(line["tax"]), Decimal(line["rate"])
        if not tax:
            continue
        if name.upper() == "GST":
            # Sold inside the state: half goes to the centre and half to the state.
            half = (tax / 2).quantize(Decimal("0.01"))
            rows.append(pair(f"{prefix}CGST {number(rate / 2)}%", money(tax - half)))
            rows.append(pair(f"{prefix}SGST {number(rate / 2)}%", money(half)))
        else:
            rows.append(pair(f"{prefix}{name} {number(rate)}%", money(tax)))
    if not rows and order.tax:
        rows.append(pair(f"{prefix}{name}", money(order.tax)))
    return rows


def bill(order, *, copy_number=1) -> dict:
    restaurant = order.restaurant
    settings = getattr(restaurant, "settings", None)
    with_gst = bool(order.tax and settings and settings.gstin)
    rows = _shop(restaurant)
    heading = "Cancelled bill" if order.status == order.Status.CANCELLED else "Tax invoice" if with_gst else "Bill"
    rows.append(text(heading, align="center", bold=True))
    if copy_number > 1:
        rows.append(text(f"Duplicate copy {copy_number}", align="center"))
    rows += [RULE, pair(order.number, moment(order.placed_at)), pair(_where(order), "")]
    if order.customer_name:
        rows.append(pair(order.customer_name, order.customer_phone))
    if order.delivery_address:
        rows.append(text(order.delivery_address))
    rows += [RULE, {"t": "item", "name": "Item", "qty": "Qty", "rate": "Rate", "amount": "Amount", "bold": True}]
    for item in order.items.all():
        extras = list(item.modifiers.all())
        each = item.unit_price + sum((extra.price for extra in extras), ZERO)
        rows.append(
            {
                "t": "item",
                "name": item.name,
                "qty": number(item.quantity),
                "rate": money(each),
                "amount": money(each * item.quantity),
            }
        )
        rows += [text(f"   + {extra.name}", size=0.9) for extra in extras]
    rows += [RULE, pair("Subtotal", money(order.subtotal))]
    if order.discount:
        rows.append(pair("Discount", f"-{money(order.discount)}"))
    rows += _tax_rows(order)
    if order.packaging_fee:
        rows.append(pair("Packaging", money(order.packaging_fee)))
    if order.delivery_fee:
        rows.append(pair("Delivery", money(order.delivery_fee)))
    rows += [RULE, pair("TOTAL", f"₹{money(order.total)}", bold=True, size=1.5)]
    for payment in order.payments.all():
        refund = payment.kind == payment.Kind.REFUND
        rows.append(pair(f"{'Refund' if refund else 'Paid'} · {payment.method}", f"{'-' if refund else ''}{money(payment.amount)}"))
    if order.status != order.Status.CANCELLED and order.balance > 0:
        label = "On account" if order.on_credit else "To pay"
        rows.append(pair(label, f"₹{money(order.balance)}", bold=True))
    footer = settings.invoice_footer.strip() if settings else ""
    rows += [RULE, text(footer or "Thank you. Please visit again.", align="center")]
    return {"title": f"Bill {order.number}", "rows": rows}


def purchase_bill(purchase) -> dict:
    rows = _shop(purchase.restaurant)
    supplier = purchase.supplier
    rows += [
        text("Purchase", align="center", bold=True),
        RULE,
        pair(purchase.number, moment(purchase.created_at)),
        pair(supplier.name, getattr(supplier, "phone", "") or ""),
        RULE,
        {"t": "item", "name": "Item", "qty": "Qty", "rate": "Rate", "amount": "Amount", "bold": True},
    ]
    subtotal = ZERO
    for line in purchase.lines.all():
        subtotal += line.line_amount
        unit = line.unit_code or line.item.unit.code
        rows.append(
            {
                "t": "item",
                "name": line.item.name,
                "qty": f"{number(line.quantity)} {unit}",
                "rate": money(line.unit_cost),
                "amount": money(line.line_amount),
            }
        )
    rows += [RULE, pair("Subtotal", money(subtotal))]
    if purchase.tax_rate:
        rows.append(pair(f"Tax {number(purchase.tax_rate)}%", money(purchase.total - subtotal)))
    rows.append(pair("TOTAL", f"₹{money(purchase.total)}", bold=True, size=1.5))
    if purchase.returned_amount:
        rows.append(pair("Goods returned", f"-{money(purchase.returned_amount)}"))
    rows.append(pair("Paid", money(purchase.amount_paid)))
    rows.append(pair("Still to pay", f"₹{money(purchase.pending_amount)}", bold=True))
    if purchase.due_date:
        rows.append(pair("Pay by", f"{purchase.due_date:%d %b %Y}"))
    if purchase.notes:
        rows += [RULE, text(purchase.notes)]
    return {"title": f"Purchase {purchase.number}", "rows": rows}


def test_page(printer) -> dict:
    return {
        "title": f"Test {printer.name}",
        "rows": [
            text(printer.restaurant.name, align="center", size=1.5, bold=True),
            text("Test print", align="center", bold=True),
            RULE,
            pair(printer.name, printer.get_paper_display()),
            pair("Printed", moment(timezone.now())),
            RULE,
            text("English: 1 × Chicken biriyani ₹180.00"),
            text("മലയാളം: 1 × ചിക്കൻ ബിരിയാണി ₹180.00"),
            text("हिन्दी: 1 × चिकन बिरयानी ₹180.00"),
            RULE,
            text("If both edges of the line above are visible, the paper size is right.", align="center"),
        ],
    }


_FONT = '"Noto Sans", "Noto Sans Malayalam", "Noto Sans Devanagari", "Nirmala UI", system-ui, Arial, sans-serif'
_WIDTH = {"58": "48mm", "80": "72mm", "a4": "100%"}


def as_html(document: dict, paper: str) -> str:
    """The inside of a page for the browser's print window. Everything from people is escaped."""
    parts = []
    for row in document["rows"]:
        size = row.get("size", 1)
        style = f"font-size:{size}em;" if size != 1 else ""
        style += "font-weight:700;" if row.get("bold") else ""
        if row["t"] == "text":
            parts.append(f'<p style="{style}text-align:{escape(row["align"])};white-space:pre-wrap">{escape(row["text"])}</p>')
        elif row["t"] == "pair":
            parts.append(f'<div class="pair" style="{style}"><span>{escape(row["left"])}</span><span>{escape(row["right"])}</span></div>')
        elif row["t"] == "item":
            cells = "".join(f"<span>{escape(row[name])}</span>" for name in ("name", "qty", "rate", "amount"))
            parts.append(f'<div class="item" style="{style}">{cells}</div>')
        elif row["t"] == "rule":
            parts.append("<hr>")
        else:
            parts.append("<br>")
    return f'<main class="p{paper}">{"".join(parts)}</main>'


def page_css(paper: str) -> str:
    narrow = paper != "a4"
    columns = {"58": "1fr 2.4em 4.2em", "80": "1fr 3em 4.8em 5.4em", "a4": "1fr 7em 8em 9em"}[paper]
    sizes = {"58": "11px", "80": "12px", "a4": "13px"}
    return f"""
  @page {{ margin: {"0" if narrow else "14mm"}; }}
  body {{ margin: 0; color: #000; background: #fff; font: {sizes[paper]}/1.4 {_FONT}; }}
  main {{ width: {_WIDTH[paper]}; margin: 0 auto; padding: {"2mm 0 6mm" if narrow else "0"}; }}
  p {{ margin: 0; overflow-wrap: anywhere; }} hr {{ border: 0; border-top: 1px dashed #000; margin: 4px 0; }}
  .pair {{ display: flex; justify-content: space-between; gap: 8px; }} .pair span:last-child {{ text-align: right; }}
  .item {{ display: grid; grid-template-columns: {columns}; gap: 4px; }}
  .item span:not(:first-child) {{ text-align: right; }}
  .p58 .item span:nth-child(3) {{ display: none; }}
"""
