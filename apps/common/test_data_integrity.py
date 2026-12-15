"""Rules that stop stock, money and books from being changed behind the system's back."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.accounting.models import JournalEntry
from apps.accounting.services import balance_sheet, create_journal, gst_summary, sync_operational_books, trial_balance
from apps.billing.services import provision_restaurant
from apps.inventory.models import InventoryItem, InventoryLedger, PurchaseOrder, Supplier, Unit
from apps.inventory.services import post_ledger, receive_purchase
from apps.menu.models import MenuItem
from apps.orders.services import cancel_order, create_order
from apps.production.models import ProductionBatch, Recipe
from apps.staff.models import PayrollPayment, PayrollRun, StaffProfile

User = get_user_model()
pytestmark = pytest.mark.django_db


def _shop(name):
    owner = User.objects.create_user(email=f"{name}@test.com", password="demo1234", user_kind="staff")
    restaurant = provision_restaurant(owner=owner, name=name)
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(owner)}", HTTP_X_RESTAURANT_ID=str(restaurant.id)
    )
    kg, _ = Unit.objects.get_or_create(code="kg", defaults={"name": "Kilogram", "kind": "mass", "to_base": 1})
    rice = InventoryItem.objects.create(
        restaurant=restaurant, name="Rice", unit=kg, quantity=Decimal("10"), cost=Decimal("60")
    )
    supplier = Supplier.objects.create(restaurant=restaurant, name="Nila")
    return SimpleNamespace(restaurant=restaurant, owner=owner, api=client, kg=kg, rice=rice, supplier=supplier)


@pytest.fixture
def shop():
    return _shop("Integrity One")


def _purchase(shop, **extra):
    body = {
        "supplier": str(shop.supplier.id),
        "lines": [{"item": str(shop.rice.id), "quantity": "5", "unit_cost": "100"}],
        **extra,
    }
    return shop.api.post("/api/v1/inventory/purchases/", body, format="json")


def _stock(shop):
    return InventoryItem.objects.get(pk=shop.rice.pk).quantity


# --- one restaurant cannot touch another -------------------------------------------------


def test_purchase_cannot_use_another_restaurants_item_or_supplier(shop):
    other = _shop("Integrity Two")
    lines = [{"item": str(shop.rice.id), "quantity": "5", "unit_cost": "1"}]
    assert _purchase(other, lines=lines).status_code == 400
    assert _purchase(other, supplier=str(shop.supplier.id)).status_code == 400
    assert PurchaseOrder.objects.count() == 0


def test_recipe_update_cannot_use_another_restaurants_item(shop):
    other = _shop("Integrity Two")
    recipe = Recipe.objects.create(restaurant=other.restaurant, name="Rice bowl")
    line = {"inventory_item": str(shop.rice.id), "quantity": "1", "unit_code": "kg"}
    res = other.api.patch(f"/api/v1/production/recipes/{recipe.id}/", {"ingredients": [line]}, format="json")
    assert res.status_code == 400
    assert recipe.ingredients.count() == 0


def test_shared_units_are_read_only(shop):
    assert shop.api.get("/api/v1/inventory/units/").status_code == 200
    assert shop.api.patch(f"/api/v1/inventory/units/{shop.kg.id}/", {"to_base": "9"}, format="json").status_code == 405


# --- stock -----------------------------------------------------------------------------------


def test_stale_copies_do_not_lose_a_stock_movement(shop):
    first = InventoryItem.objects.get(pk=shop.rice.pk)
    second = InventoryItem.objects.get(pk=shop.rice.pk)
    post_ledger(restaurant=shop.restaurant, item=first, entry_type="adjustment", quantity=Decimal("-4"))
    entry = post_ledger(restaurant=shop.restaurant, item=second, entry_type="adjustment", quantity=Decimal("-3"))
    assert _stock(shop) == entry.balance_after == Decimal("3")


@pytest.mark.django_db(transaction=True)
def test_simultaneous_receipts_add_stock_once():
    shop = _shop("Integrity Race")
    po_id = _purchase(shop).data["id"]

    def receive(_):
        try:
            receive_purchase(PurchaseOrder.objects.get(pk=po_id))
            return "ok"
        except ValueError:
            return "refused"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(receive, range(5)))
    assert results.count("ok") == 1
    assert _stock(shop) == Decimal("15")
    assert InventoryLedger.objects.filter(item=shop.rice, entry_type="purchase").count() == 1


@pytest.mark.parametrize("quantity", ["-999", "0", "abc", None])
def test_bad_adjustment_is_refused_clearly(shop, quantity):
    res = shop.api.post(f"/api/v1/inventory/items/{shop.rice.id}/adjust/", {"quantity": quantity}, format="json")
    assert res.status_code == 400
    assert _stock(shop) == Decimal("10")


def test_received_purchase_cannot_be_cancelled_edited_or_deleted(shop):
    url = f"/api/v1/inventory/purchases/{_purchase(shop).data['id']}/"
    assert shop.api.patch(url, {"status": "received"}, format="json").status_code == 400
    assert shop.api.post(url + "receive/").status_code == 200
    assert shop.api.patch(url, {"status": "cancelled"}, format="json").status_code == 400
    assert shop.api.patch(url, {"tax_rate": "18"}, format="json").status_code == 400
    assert shop.api.delete(url).status_code == 400
    assert shop.api.patch(url, {"notes": "Bill in file 3"}, format="json").status_code == 200
    assert _stock(shop) == Decimal("15")


def test_unreceived_purchase_can_still_be_cancelled_or_deleted(shop):
    url = f"/api/v1/inventory/purchases/{_purchase(shop).data['id']}/"
    assert shop.api.patch(url, {"status": "cancelled"}, format="json").status_code == 200
    assert shop.api.delete(url).status_code == 204


def test_negative_purchase_is_refused(shop):
    lines = [{"item": str(shop.rice.id), "quantity": "-5", "unit_cost": "100"}]
    assert _purchase(shop, lines=lines).status_code == 400


def test_completed_batch_cannot_be_reopened_to_use_stock_twice(shop):
    recipe = Recipe.objects.create(restaurant=shop.restaurant, name="Cooked rice", yield_qty=10)
    recipe.ingredients.create(inventory_item=shop.rice, quantity=1, unit_code="kg")
    batch = ProductionBatch.objects.create(
        restaurant=shop.restaurant, recipe=recipe, product_name="Cooked rice", planned_qty=10
    )
    url = f"/api/v1/production/batches/{batch.id}/"
    assert shop.api.patch(url, {"status": "completed"}, format="json").status_code == 400
    assert shop.api.patch(url, {"status": "in_progress"}, format="json").status_code == 200
    assert shop.api.post(url + "complete/").status_code == 200
    assert shop.api.patch(url, {"status": "planned", "posted": False}, format="json").status_code == 400
    shop.api.post(url + "complete/")
    assert shop.api.delete(url).status_code == 400
    assert _stock(shop) == Decimal("9")


# --- payroll and orders ----------------------------------------------------------------------


def test_wage_is_paid_only_by_recording_a_payment(shop):
    staff = StaffProfile.objects.create(restaurant=shop.restaurant, name="Raju", wage_type="daily", wage_amount=600)
    body = {"staff": str(staff.id), "amount": "600", "date": str(timezone.localdate())}
    wage = shop.api.post("/api/v1/staff/wages/", body, format="json").data
    url = f"/api/v1/staff/wages/{wage['id']}/"
    assert shop.api.patch(url, {"payment_status": "paid"}, format="json").status_code == 405
    shop.api.post(url + "approve/")
    assert shop.api.post(url + "settle/", {"amount": "200"}, format="json").status_code == 200
    assert PayrollPayment.objects.count() == 1
    # Typing the wage again must not wipe out the payment.
    assert shop.api.post("/api/v1/staff/wages/", {**body, "amount": "300"}, format="json").status_code == 400
    assert shop.api.delete(url).status_code == 400


def test_payroll_run_cannot_be_marked_paid_or_reapproved(shop):
    run = PayrollRun.objects.create(restaurant=shop.restaurant, period="2026-11", total=500, status="paid")
    url = f"/api/v1/staff/payroll/{run.id}/"
    assert shop.api.patch(url, {"status": "paid"}, format="json").status_code == 405
    assert shop.api.post(url + "approve/").status_code == 400


def _order(shop):
    item, _ = MenuItem.objects.get_or_create(
        restaurant=shop.restaurant, name="Biriyani", defaults={"price": Decimal("100")}
    )
    data = {"order_type": "takeaway", "packaging_fee": "10", "items": [{"menu_item": str(item.id), "quantity": 1}]}
    order = create_order(restaurant=shop.restaurant, user=shop.owner, data=data)
    order.refresh_from_db()
    return order


def test_order_total_and_payment_cannot_be_typed_over(shop):
    url = f"/api/v1/orders/{_order(shop).id}/"
    assert shop.api.patch(url, {"total": "1", "payment_status": "paid"}, format="json").status_code == 405
    assert shop.api.delete(url).status_code == 405


# --- books -------------------------------------------------------------------------------------


def _set_tax(shop, rate, inclusive=False):
    shop.restaurant.settings.tax_rate = Decimal(rate)
    shop.restaurant.settings.tax_inclusive = inclusive
    shop.restaurant.settings.save()


def _books(shop):
    result = trial_balance(shop.restaurant)
    assert result["balanced"]
    return {row["code"]: row["debit"] or row["credit"] for row in result["rows"] if row["debit"] or row["credit"]}


def test_books_use_the_tax_on_the_bill_once(shop):
    _set_tax(shop, "5")
    order = _order(shop)
    assert order.total == Decimal("115.00")
    today = timezone.localdate()
    sync_operational_books(shop.restaurant, day=today)
    # Not paid yet, so the customer owes it. No cash has come in.
    expected = {"1100": Decimal("115"), "4100": Decimal("100"), "4300": Decimal("10")}
    assert _books(shop) == {**expected, "2210": Decimal("2.5"), "2220": Decimal("2.5")}
    # A later change of rate must not rewrite the tax on bills already given out.
    _set_tax(shop, "18")
    outward = gst_summary(shop.restaurant, date_from=today, date_to=today)["outward"]
    assert (outward["taxable_value"], outward["total_tax"]) == (Decimal("100"), Decimal("5"))


def test_inclusive_prices_split_into_value_and_tax(shop):
    _set_tax(shop, "5", inclusive=True)
    _order(shop)
    today = timezone.localdate()
    outward = gst_summary(shop.restaurant, date_from=today, date_to=today)["outward"]
    assert (outward["taxable_value"], outward["total_tax"]) == (Decimal("95.24"), Decimal("4.76"))


def test_shop_without_gst_has_no_tax_in_books_or_report(shop):
    _set_tax(shop, "0")
    _order(shop)
    today = timezone.localdate()
    sync_operational_books(shop.restaurant, day=today)
    assert not {"2210", "2220"} & set(_books(shop))
    assert gst_summary(shop.restaurant, date_from=today, date_to=today)["outward"]["total_tax"] == 0


def test_syncing_again_corrects_the_day_with_a_reversal(shop):
    _set_tax(shop, "5")
    today = timezone.localdate()
    first = _order(shop)
    sync_operational_books(shop.restaurant, day=today)
    _order(shop)
    for _ in range(2):  # the second sync has nothing to change
        sync_operational_books(shop.restaurant, day=today)
    assert _books(shop)["1100"] == Decimal("230")
    assert JournalEntry.objects.filter(restaurant=shop.restaurant).count() == 2
    cancel_order(first)
    sync_operational_books(shop.restaurant, day=today)
    assert _books(shop)["1100"] == Decimal("115")
    # The sale is reversed with its own entry. The first entry is still there.
    assert JournalEntry.objects.filter(restaurant=shop.restaurant).count() == 3


def test_cancelling_every_order_clears_the_day_and_it_can_be_posted_again(shop):
    today = timezone.localdate()
    cancel_order_first = _order(shop)
    sync_operational_books(shop.restaurant, day=today)
    cancel_order(cancel_order_first)
    sync_operational_books(shop.restaurant, day=today)
    assert _books(shop) == {}
    _order(shop)
    sync_operational_books(shop.restaurant, day=today)
    assert _books(shop)["1100"] == Decimal("115")


def _journal(shop, day):
    lines = [{"account_code": "1010", "debit": 100}, {"account_code": "4100", "credit": 100}]
    return create_journal(restaurant=shop.restaurant, entry_date=day, lines=lines)


def test_balance_sheet_still_balances_in_the_next_year(shop):
    _journal(shop, date(2025, 6, 1))
    assert balance_sheet(shop.restaurant, as_of=date(2026, 1, 1))["balanced"]


def test_posted_journal_is_reversed_not_edited(shop):
    url = f"/api/v1/accounting/journals/{_journal(shop, timezone.localdate()).id}/"
    assert shop.api.patch(url, {"status": "void"}, format="json").status_code == 405
    assert shop.api.delete(url).status_code == 400
    first = shop.api.post(url + "reverse/")
    again = shop.api.post(url + "reverse/")
    assert first.status_code == 201 and first.data["id"] == again.data["id"]
    assert _books(shop) == {}
