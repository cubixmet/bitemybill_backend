"""Sizes and add-ons, short codes, suggestions, combos on bills, printer rules, routine tasks, waste approval and locked bills."""

import io
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from django.utils import timezone
from PIL import Image

from apps.accounting.test_money_flow import API, _assert_agree, _shop
from apps.accounting.test_people_and_bills import _as, _get, _post
from apps.customers.models import RestaurantCustomer
from apps.inventory.models import InventoryLedger
from apps.menu.models import ComboComponent, MenuCategory, MenuItem, MenuModifierGroup
from apps.orders.models import KitchenTicketItem, Order, OrderEdit
from apps.printing import documents
from apps.printing.models import Printer, PrintJob
from apps.printing.services import share_lines
from apps.todos.models import Routine, Todo
from apps.todos.routines import make_due

pytestmark = pytest.mark.django_db


@pytest.fixture
def shop(settings, tmp_path):
    settings.PRIVATE_MEDIA_ROOT = tmp_path
    s = _shop("Upgrades One")
    s.conf = s.restaurant.settings
    s.conf.tax_enabled = False
    s.conf.save()
    s.burger, s.juice, s.fries = (
        MenuItem.objects.create(restaurant=s.restaurant, name=name, price=price, station=station)
        for name, price, station in (("Burger", 150, "Grill"), ("Juice", 60, "Bar"), ("Fries", 40, "Fryer"))
    )
    s.combo = MenuItem.objects.create(restaurant=s.restaurant, name="Burger Meal", price=199, is_combo=True)
    for dish in (s.burger, s.juice, s.fries):
        ComboComponent.objects.create(combo=s.combo, item=dish)
    return s


SIZES = {
    "kind": "variant", "name": "Size", "required": True,
    "options": [{"name": "Small", "price": "90", "portion": "0.5"}, {"name": "Large", "price": "180"}],
}  # fmt: skip
EXTRAS = {"kind": "addon", "name": "Extras", "max_select": 2, "options": [{"name": n, "price": p} for n, p in (("Cheese", "20"), ("Sauce", "10"), ("Egg", "15"))]}


def _patch(s, path, body, expect=200, api=None):
    res = (api or s.api).patch(f"{API}{path}", body, format="json")
    assert res.status_code == expect, res.data
    return res.data


def _sell(s, *lines, expect=None, api=None, **extra):
    items = [{"menu_item": str(dish.pk), "name": "x", "unit_price": "1", "quantity": n, "modifiers": mods} for dish, n, mods in lines]
    return _post(s, "/orders/", {"order_type": "takeaway", "items": items, **extra}, expect=expect, api=api)


def _texts(document):
    return [str(row.get("text") or row.get("name") or row.get("left") or "") for row in document["rows"]]


def _age(order_id, hours):
    then = timezone.now() - timedelta(hours=hours)
    Order.objects.filter(pk=order_id).update(completed_at=then, placed_at=then)


# --- 1, 7, 8, 9: the menu ------------------------------------------------------------------------


def test_short_codes_are_unique_in_a_restaurant_and_found_by_search(shop):
    dish = _patch(shop, f"/menu/items/{shop.burger.pk}/", {"short_code": " bg1 "})
    assert dish["short_code"] == "BG1"
    _patch(shop, f"/menu/items/{shop.juice.pk}/", {"short_code": "Bg1"}, expect=400)
    _patch(shop, f"/menu/items/{shop.juice.pk}/", {"short_code": "b g"}, expect=400)
    _patch(shop, f"/menu/items/{shop.burger.pk}/", {"short_code": "BG1", "price": "151"})
    _patch(shop, f"/menu/items/{shop.juice.pk}/", {"short_code": ""})
    _patch(shop, f"/menu/items/{shop.fries.pk}/", {"short_code": ""})
    assert [row["name"] for row in _get(shop, "/menu/items/?search=bg1")] == ["Burger"]
    other = _shop("Upgrades Two")
    MenuItem.objects.create(restaurant=other.restaurant, name="Bagel", price=1, short_code="BG1")
    shop.combo.delete()
    assert shop.api.delete(f"{API}/menu/items/{shop.burger.pk}/").status_code == 204
    _patch(shop, f"/menu/items/{shop.juice.pk}/", {"short_code": "BG1"})


def test_sizes_and_extras_are_priced_by_the_menu(shop):
    _patch(shop, f"/menu/items/{shop.burger.pk}/", {"modifier_groups": [SIZES, EXTRAS]})
    shop.burger.refresh_from_db()
    assert shop.burger.price == 90, "the menu shows the smallest size"
    _sell(shop, (shop.burger, 1, []), expect=400)
    _sell(shop, (shop.burger, 1, [{"name": "Small"}, {"name": "Large"}]), expect=400)
    _sell(shop, (shop.burger, 1, [{"name": "Small"}] + [{"name": n} for n in ("Cheese", "Sauce", "Egg")]), expect=400)
    _sell(shop, (shop.burger, 1, [{"name": "Small"}, {"name": "Cheese"}, {"name": "cheese"}]), expect=400)
    _sell(shop, (shop.burger, 1, [{"name": "Gold"}]), expect=400)
    order = _sell(shop, (shop.burger, 2, [{"name": "Large", "price": "1"}, {"name": "Cheese", "price": "0"}, {"name": "Sauce"}]))
    line = order["items"][0]
    assert (line["name"], line["variant"], line["unit_price"], order["total"]) == ("Burger (Large)", "Large", "180.00", "420.00")
    assert [m["name"] for m in line["modifiers"]] == ["Cheese", "Sauce"]
    kot = _post(shop, f"/orders/{order['id']}/send_kot/")["lines"][0]
    assert (kot["name"], kot["instructions"]) == ("Burger (Large)", "Cheese, Sauce")


def test_groups_can_be_edited_and_old_bills_stay(shop):
    path = f"/menu/items/{shop.burger.pk}/"
    groups = _patch(shop, path, {"modifier_groups": [SIZES, EXTRAS]})["modifier_groups"]
    order = _sell(shop, (shop.burger, 1, [{"option": groups[0]["options"][1]["id"]}]))
    groups[0]["options"][1]["price"] = "200"
    groups[0]["required"] = False
    again = _patch(shop, path, {"modifier_groups": groups[:1], "price": "150"})["modifier_groups"]
    assert [g["id"] for g in again] == [groups[0]["id"]] and again[0]["options"][1]["id"] == groups[0]["options"][1]["id"]
    assert MenuModifierGroup.objects.filter(item=shop.burger).count() == 1
    assert _get(shop, f"/orders/{order['id']}/")["total"] == "180.00"
    assert _sell(shop, (shop.burger, 1, []))["total"] == "150.00", "an optional size may be left out"
    _patch(shop, path, {"modifier_groups": [SIZES, {**SIZES, "name": "Another"}]}, expect=400)
    _patch(shop, path, {"modifier_groups": [{**SIZES, "options": []}]}, expect=400)


def test_another_restaurants_option_is_never_taken_over(shop):
    other = _shop("Upgrades Three")
    dish = MenuItem.objects.create(restaurant=other.restaurant, name="Theirs", price=10)
    theirs = _patch(other, f"/menu/items/{dish.pk}/", {"modifier_groups": [EXTRAS]})["modifier_groups"]
    _patch(shop, f"/menu/items/{shop.burger.pk}/", {"modifier_groups": theirs})
    assert [g["id"] for g in _get(other, f"/menu/items/{dish.pk}/")["modifier_groups"]] == [theirs[0]["id"]]


def test_half_a_portion_takes_half_the_stock(shop):
    before = shop.rice.quantity
    MenuItem.objects.filter(pk=shop.burger.pk).update(stock_item=shop.rice, stock_qty=2)
    _patch(shop, f"/menu/items/{shop.burger.pk}/", {"modifier_groups": [SIZES]})
    order = _sell(shop, (shop.burger, 1, [{"name": "Small"}]))
    _post(shop, f"/orders/{order['id']}/send_kot/")
    shop.rice.refresh_from_db()
    assert before - shop.rice.quantity == D("1")


def test_suggestions(shop):
    path = f"/menu/items/{shop.burger.pk}/"
    assert _patch(shop, path, {"suggestions": [str(shop.juice.pk)]})["suggestions"] == [shop.juice.pk]
    _patch(shop, path, {"suggestions": [str(shop.burger.pk)]}, expect=400)
    other = _shop("Upgrades Four")
    theirs = MenuItem.objects.create(restaurant=other.restaurant, name="Theirs", price=1)
    _patch(shop, path, {"suggestions": [str(theirs.pk)]}, expect=400)


def test_a_category_is_made_once_and_can_come_back(shop):
    made = _post(shop, "/menu/categories/", {"name": "Cold  Drinks"})
    assert made["name"] == "Cold Drinks"
    _post(shop, "/menu/categories/", {"name": "cold drinks"}, expect=400)
    assert shop.api.delete(f"{API}/menu/categories/{made['id']}/").status_code == 204
    _post(shop, "/menu/categories/", {"name": "Cold Drinks"})


# --- 6: phone, 14: decimals ----------------------------------------------------------------------


def test_a_phone_number_links_or_adds_the_customer(shop):
    first = _sell(shop, (shop.juice, 1, []), customer_name="Beena", customer_phone="+91 98470 12345")
    again = _sell(shop, (shop.juice, 1, []), customer_phone="9847012345")
    assert first["customer"] == again["customer"] and again["customer_name"] == "Beena"
    assert (first["customer_name"], first["customer_phone"]) == ("Beena", "9847012345")
    _sell(shop, (shop.juice, 1, []), customer_phone="123", expect=400)
    assert _sell(shop, (shop.juice, 1, []), customer_name="Walk in")["customer"] is None
    assert RestaurantCustomer.objects.filter(restaurant=shop.restaurant, phone="9847012345").count() == 1
    page = _texts(documents.bill(Order.objects.get(pk=first["id"])))
    assert "Customer: Beena" in page and "Phone: 9847012345" in page


def test_weights_to_the_gram_add_up(shop):
    MenuItem.objects.filter(pk=shop.juice.pk).update(price=D("333.33"))
    order = _sell(shop, (shop.juice, "0.125", []), (shop.juice, "0.333", []))
    # 41.66625 and 110.99889
    assert (order["items"][0]["quantity"], order["subtotal"], order["total"]) == ("0.125", "152.67", "152.67")
    saved = Order.objects.get(pk=order["id"])
    amounts = [row["amount"] for row in documents.bill(saved)["rows"] if row["t"] == "item"][1:]
    assert sum(map(D, amounts)) == saved.subtotal
    paid = _post(shop, f"/orders/{order['id']}/collect_payment/", {"payment_mode": "Cash"})
    assert (paid["payment_status"], paid["balance"]) == ("paid", "0.00")
    _assert_agree(shop)


# --- 2, 4, 5, 10: printing -----------------------------------------------------------------------


def _printer(s, name, *, stations=(), items=(), categories=(), **extra):
    printer = Printer.objects.create(restaurant=s.restaurant, name=name, purpose="kitchen", stations=list(stations), **extra)
    printer.items.set(items)
    printer.categories.set(categories)
    return printer


def _shares(s, order_id):
    lines = list(KitchenTicketItem.objects.filter(ticket__order=order_id).select_related("order_item"))
    printers = list(Printer.objects.filter(restaurant=s.restaurant).order_by("name"))
    return {p.name: sorted(line.name for line in mine) for p, mine in share_lines(lines, printers)}


def test_the_closest_rule_picks_the_printer(shop):
    drinks = MenuCategory.objects.create(restaurant=shop.restaurant, name="Drinks")
    shop.juice.categories.set([drinks])
    MenuItem.objects.filter(pk=shop.juice.pk).update(category=drinks)
    shake = MenuItem.objects.create(restaurant=shop.restaurant, name="Shake", price=80, category=drinks)
    _printer(shop, "A grill", stations=["Grill", "Bar"])
    _printer(shop, "B bar", categories=[drinks])
    _printer(shop, "C dessert", items=[shake])
    order = _sell(shop, (shop.combo, 1, []), (shake, 1, []), (shop.juice, 1, []))
    _post(shop, f"/orders/{order['id']}/send_kot/")
    assert _shares(shop, order["id"]) == {
        "A grill": ["Burger (Burger Meal)", "Fries (Burger Meal)"],  # nobody has fries, so the first printer takes them
        "B bar": ["Juice", "Juice (Burger Meal)"],
        "C dessert": ["Shake"],
    }
    _printer(shop, "D pass")
    assert len(_shares(shop, order["id"])["D pass"]) == 5, "a printer without rules prints everything"
    assert "Fries (Burger Meal)" not in _shares(shop, order["id"])["A grill"]


def test_printers_are_set_up_through_the_api(shop):
    drinks = MenuCategory.objects.create(restaurant=shop.restaurant, name="Drinks")
    body = {"name": "Bar", "purpose": "kitchen", "categories": [str(drinks.pk)], "items": [str(shop.fries.pk)]}
    made = _post(shop, "/printing/printers/", body)
    assert (made["categories"], made["items"]) == ([drinks.pk], [shop.fries.pk])
    other = _shop("Upgrades Five")
    theirs = MenuCategory.objects.create(restaurant=other.restaurant, name="Theirs")
    _post(shop, "/printing/printers/", {**body, "categories": [str(theirs.pk)]}, expect=400)


def test_each_paper_comes_out_once(shop):
    _printer(shop, "Grill", stations=["Grill"])
    _printer(shop, "Bar", stations=["Bar", "Fryer"])
    Printer.objects.create(restaurant=shop.restaurant, name="Till", purpose="bill")
    order = _sell(shop, (shop.combo, 1, []))
    _post(shop, f"/orders/{order['id']}/send_kot/")
    ask = {"kind": "kot", "order": order["id"], "auto": True}
    first, second = _post(shop, "/printing/jobs/", ask)["jobs"], _post(shop, "/printing/jobs/", ask)["jobs"]
    assert sorted(job["printer_name"] for job in first) == ["Bar", "Grill"] and not any(job["made"] for job in second)
    assert [j["printer_name"] for j in _post(shop, "/printing/jobs/", {"kind": "bill", "order": order["id"]})["jobs"]] == ["Till"]
    assert PrintJob.objects.count() == 3
    rows = PrintJob.objects.get(printer_name="Grill").document["rows"]
    assert rows[0]["text"] == order["number"] and rows[0]["size"] == max(row.get("size", 1) for row in rows) >= 2.5


def test_a_combo_on_the_bill(shop):
    order = _sell(shop, (shop.combo, 2, []), (shop.juice, 1, []))
    page = _texts(documents.bill(Order.objects.get(pk=order["id"])))
    at = page.index("COMBO: Burger Meal")
    assert page[at + 1 : at + 6] == [
        "   Combo includes:", "   • 2 × Burger", "   • 2 × Juice", "   • 2 × Fries", "   Separately ₹500.00, you save ₹102.00",
    ]  # fmt: skip
    assert "Juice" in page and order["total"] == "458.00"


def test_the_banner(shop):
    out = io.BytesIO()
    Image.new("RGBA", (1200, 300), (200, 0, 0, 90)).save(out, "PNG")
    out.seek(0)
    out.name = "banner.png"
    path = f"{API}/restaurants/current/bill-banner/"
    saved = shop.api.put(path, {"image": out}, format="multipart")
    assert saved.status_code == 200 and saved.data["image"].startswith("data:image/png;base64,")
    assert _as(shop, "waiter").delete(path).status_code == 403
    bad = io.BytesIO(b"not a picture")
    bad.name = "x.png"
    assert shop.api.put(path, {"image": bad}, format="multipart").status_code == 400
    _patch(shop, "/restaurants/current/settings/", {"bill_banner_text": "Happy <Onam>"})
    order = _sell(shop, (shop.juice, 1, []))
    job = _post(shop, "/printing/jobs/", {"kind": "bill", "order": order["id"]})["jobs"][0]
    assert 'class="banner"' in job["page"]["html"] and "Happy &lt;Onam&gt;" in job["page"]["html"]
    assert "base64" not in str(PrintJob.objects.get().document), "the picture is not copied into every print"
    assert shop.api.delete(path).status_code == 204
    assert _get(shop, "/restaurants/current/bill-banner/") == {"image": ""}


# --- 3: routine tasks ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rule,day,due",
    [
        ({"frequency": "daily"}, date(2027, 2, 3), True),
        ({"frequency": "weekly", "weekdays": [0, 4]}, date(2027, 2, 1), True),
        ({"frequency": "weekly", "weekdays": [0, 4]}, date(2027, 2, 2), False),
        ({"frequency": "monthly", "month_day": 31}, date(2027, 2, 28), True),
        ({"frequency": "monthly", "month_day": 31}, date(2028, 2, 28), False),
        ({"frequency": "daily", "ends_on": date(2027, 1, 31)}, date(2027, 2, 1), False),
        ({"frequency": "daily"}, date(2026, 12, 31), False),
    ],
)
def test_when_a_routine_is_due(rule, day, due):
    assert Routine(starts_on=date(2027, 1, 1), **rule).falls_on(day) is due


def test_routine_tasks_are_made_once_and_counted(shop):
    today = timezone.localdate()
    body = {"title": "Clean the grill", "frequency": "daily", "due_time": "00:00", "starts_on": str(today - timedelta(days=2))}
    routine = _post(shop, "/todos/routines/", body)
    cook = _as(shop, "kitchen")
    for api in (shop.api, cook):
        rows = api.get(f"{API}/todos/?kind=routine").data
        assert len(rows) == 3 and all(row["overdue"] and row["frequency"] == "daily" for row in rows)
    make_due(shop.restaurant, today)
    assert Todo.objects.count() == 3
    done = _post(shop, f"/todos/{rows[0]['id']}/complete/", api=cook)
    assert done["completed_by_name"] and not done["overdue"]
    total = _get(shop, "/todos/routines/progress/")["total"]
    assert (total["due"], total["done"], total["late"], total["overdue"], total["percent"]) == (3, 1, 1, 2, 33)
    # Staff mark tasks. They do not change or remove them.
    _post(shop, "/todos/routines/", body, expect=403, api=cook)
    _patch(shop, f"/todos/{rows[1]['id']}/", {"title": "Rest"}, expect=403, api=cook)
    assert cook.delete(f"{API}/todos/{rows[1]['id']}/").status_code == 403
    # Ending the routine takes away what is open today and keeps the history.
    assert shop.api.delete(f"{API}/todos/routines/{routine['id']}/").status_code == 204
    make_due(shop.restaurant, today + timedelta(days=1))
    assert Todo.objects.filter(routine_day__lt=today).count() == 2 and Todo.objects.filter(routine_day__gt=today).count() == 0


def test_changing_and_pausing_a_routine(shop):
    routine = _post(shop, "/todos/routines/", {"title": "Count stock", "frequency": "daily", "due_time": "23:59"})
    path = f"/todos/routines/{routine['id']}/"
    _patch(shop, path, {"title": "Count the stock"})
    assert [t.title for t in Todo.objects.all()] == ["Count the stock"]
    _patch(shop, path, {"is_active": False})
    assert not Todo.objects.exists()
    _patch(shop, path, {"is_active": True})
    make_due(shop.restaurant)
    assert Todo.objects.count() == 1
    _patch(shop, path, {"frequency": "weekly", "weekdays": []}, expect=400)


def test_a_task_for_one_person_is_only_theirs(shop):
    boss = _get(shop, "/todos/assignees/")["assignees"][0]["id"]
    _post(shop, "/todos/routines/", {"title": "Bank run", "frequency": "daily", "assigned_to": boss})
    task = Todo.objects.get()
    _post(shop, f"/todos/{task.pk}/complete/", expect=403, api=_as(shop, "kitchen"))
    _post(shop, f"/todos/{task.pk}/complete/")


# --- 15: waste -----------------------------------------------------------------------------------


def _waste(s, api=None, **extra):
    return _post(s, f"/inventory/items/{s.rice.pk}/waste/", {"quantity": "1.255", "waste_reason": "spoiled", **extra}, api=api)


def test_only_approved_waste_leaves_stock(shop):
    before = shop.rice.quantity
    cook, manager = _as(shop, "kitchen"), _as(shop, "manager")
    entry, second = _waste(shop, api=cook), _waste(shop, api=cook)
    assert entry["status"] == "pending" and not entry["can_decide"]
    shop.rice.refresh_from_db()
    assert shop.rice.quantity == before
    path = f"/inventory/waste-entries/{entry['id']}"
    _post(shop, f"{path}/approve/", expect=403, api=cook)
    done = _post(shop, f"{path}/approve/", api=manager)
    assert done["status"] == "approved" and done["submitted_by"] != done["decided_by"] != ""
    _post(shop, f"{path}/approve/", expect=400, api=manager)
    _post(shop, f"{path}/reject/", {"note": "Late"}, expect=400, api=manager)
    shop.rice.refresh_from_db()
    assert before - shop.rice.quantity == D("1.255")
    path = f"/inventory/waste-entries/{second['id']}"
    _post(shop, f"{path}/reject/", expect=400, api=manager)
    assert _post(shop, f"{path}/reject/", {"note": "It was fine"}, api=manager)["decision_note"] == "It was fine"
    shop.rice.refresh_from_db()
    assert before - shop.rice.quantity == D("1.255")
    assert InventoryLedger.objects.filter(item=shop.rice, entry_type="waste").count() == 1
    assert len(_get(shop, "/inventory/waste-entries/")) == 2
    _assert_agree(shop)


def test_leftovers_of_a_batch_wait_for_approval_too(shop):
    from apps.production.models import ProductionBatch, Recipe

    recipe = Recipe.objects.create(restaurant=shop.restaurant, name="Halwa", yield_qty=10, yield_unit="kg", prep_type="Pre-prepared")
    batch = ProductionBatch.objects.create(restaurant=shop.restaurant, recipe=recipe, product_name="Halwa", unit="kg", planned_qty=10)
    _post(shop, f"/production/batches/{batch.pk}/complete/", {"actual_qty": "10", "wastage_qty": "2.5"})
    recipe.refresh_from_db()
    assert (recipe.output_item.quantity, ProductionBatch.objects.get(pk=batch.pk).wastage_qty) == (D("10"), D("0"))
    _post(shop, f"/production/batches/{batch.pk}/balance-waste/", {"quantity": "10.001"}, expect=400)
    waiting = _get(shop, "/inventory/waste-entries/?status=pending")
    assert [row["quantity"] for row in waiting] == ["2.5000"]
    _post(shop, f"/inventory/waste-entries/{waiting[0]['id']}/approve/")
    recipe.output_item.refresh_from_db()
    assert (recipe.output_item.quantity, ProductionBatch.objects.get(pk=batch.pk).wastage_qty) == (D("7.5"), D("2.5"))


def test_nobody_but_the_owner_approves_their_own_waste(shop):
    manager = _as(shop, "manager")
    entry = _waste(shop, api=manager)
    _post(shop, f"/inventory/waste-entries/{entry['id']}/approve/", expect=403, api=manager)
    assert entry["can_decide"] is False
    mine = _waste(shop)
    assert mine["can_decide"] is True
    _post(shop, f"/inventory/waste-entries/{mine['id']}/approve/")


# --- 16: locked bills ----------------------------------------------------------------------------


def _paid(s, **extra):
    order = _sell(s, (s.juice, 2, []), **extra)
    return _post(s, f"/orders/{order['id']}/collect_payment/", {"payment_mode": "Cash"})


def test_a_bill_locks_after_a_day(shop):
    order = _paid(shop)
    path = f"/orders/{order['id']}"
    edit = {"reason": "Wrong", "discount": "10"}
    assert order["locked"] is False and order["locks_at"]
    _age(order["id"], 23.9)
    _post(shop, f"{path}/edit-bill/", edit)
    _age(order["id"], 24.1)
    assert _get(shop, f"{path}/")["locked"] is True
    said = _post(shop, f"{path}/edit-bill/", {**edit, "discount": "20"}, expect=400)
    assert "locked" in str(said["detail"])
    _post(shop, f"{path}/cancel/", expect=400)
    _post(shop, f"{path}/transition/", {"status": "cancelled"}, expect=400)
    _post(shop, f"{path}/cancel/", {"reason": "Please"}, expect=403, api=_as(shop, "waiter"))
    assert shop.api.patch(f"{API}{path}/", {"discount": "5"}, format="json").status_code == 405
    assert _get(shop, f"{path}/")["total"] == "110.00"


def test_correcting_a_locked_bill_is_on_record(shop):
    order = _paid(shop)
    path = f"/orders/{order['id']}"
    _age(order["id"], 30)
    _post(shop, f"{path}/refund/", {"refunds": [{"method": "Cash", "amount": "20"}]}, expect=400)
    after = _post(shop, f"{path}/refund/", {"refunds": [{"method": "Cash", "amount": "20"}], "reason": "Bad juice"})
    assert (after["total"], after["returned_amount"], after["subtotal"]) == ("120.00", "20.00", "120.00")
    gone = _post(shop, f"{path}/cancel/", {"reason": "Charged twice"})
    assert (gone["status"], gone["refund_due"], len(gone["items"])) == ("cancelled", "100.00", 1)
    kept = list(OrderEdit.objects.values_list("kind", "reason", "total_before", "total_after"))
    assert kept == [("refund", "Bad juice", D(120), D(100)), ("cancel", "Charged twice", D(100), D(0))]
    _post(shop, f"{path}/refund/", {"method": "Cash"})
    _assert_agree(shop)


def test_an_open_or_unpaid_bill_is_not_locked_but_a_credit_bill_is(shop):
    order = _sell(shop, (shop.juice, 1, []), customer_name="Anu", customer_phone="9847000099")
    Order.objects.filter(pk=order["id"]).update(placed_at=timezone.now() - timedelta(days=3))
    path = f"/orders/{order['id']}"
    _post(shop, f"{path}/edit-bill/", {"reason": "Still open", "discount": "1"})
    _post(shop, f"{path}/collect_payment/", {"on_credit": True})
    _age(order["id"], 25)
    _post(shop, f"{path}/edit-bill/", {"reason": "x", "discount": "2"}, expect=400)
    # Paying a debt does not change the bill.
    assert _post(shop, f"{path}/collect_payment/", {"payment_mode": "Cash"})["payment_status"] == "paid"
    assert _get(shop, f"{path}/")["locked"] is True


# --- 12: combo report ----------------------------------------------------------------------------


def test_combo_report_counts_finished_sales(shop):
    _paid(shop)  # ₹120 of juice
    for _ in range(2):
        order = _sell(shop, (shop.combo, 1, []))
        _post(shop, f"/orders/{order['id']}/collect_payment/", {"payment_mode": "Cash"})
    _post(shop, f"/orders/{order['id']}/refund/", {"refunds": [{"method": "Cash", "amount": "99"}], "reason": "Cold"})
    _sell(shop, (shop.combo, 5, []))  # not paid yet
    back = _sell(shop, (shop.combo, 3, []))
    _post(shop, f"/orders/{back['id']}/collect_payment/", {"payment_mode": "Cash"})
    _post(shop, f"/orders/{back['id']}/cancel/")
    whole = _sell(shop, (shop.combo, 4, []))
    _post(shop, f"/orders/{whole['id']}/collect_payment/", {"payment_mode": "Cash"})
    _post(shop, f"/orders/{whole['id']}/refund/", {"reason": "All of it"})
    for by in ("day", "week", "month"):
        report = _get(shop, f"/reports/combos/?by={by}")
        total = report["total"]
        assert (total["combos_sold"], total["combo_sales"], total["item_sales"], total["orders"]) == (2, 299, 120, 3)
        assert sum(row["combo_sales"] for row in report["trend"]) == 299
    assert total["saved"] == 102 and total["combo_share"] == D("71.4")
    assert [(row["name"], row["sold"], row["sales"], row["saved"]) for row in report["combos"]] == [("Burger Meal", 2, 299, 102)]
