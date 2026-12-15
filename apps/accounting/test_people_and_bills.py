"""Suppliers, bills, staff advances and customer credit. Each flow ends by comparing the books with the records."""

import io
import uuid
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from PIL import Image

from apps.accounting import books
from apps.accounting.cashbook import cashbook
from apps.accounting.test_money_flow import API, _assert_agree, _client, _net, _order, _shop
from apps.customers import credit
from apps.customers.models import CustomerStatement, RestaurantCustomer
from apps.expenses.bills import due_dates, make_upcoming
from apps.expenses.models import Bill, ExpenseCategory, RecurringBill
from apps.inventory.models import PurchaseOrder, Supplier, SupplierPayment
from apps.orders.models import Order
from apps.restaurants.models import RestaurantMembership, Role
from apps.staff.models import Attendance, StaffAdvance, StaffProfile

pytestmark = pytest.mark.django_db
TODAY = timezone.localdate


@pytest.fixture
def shop(settings, tmp_path):
    settings.PRIVATE_MEDIA_ROOT = tmp_path
    return _shop("People One")


def _post(s, path, body=None, expect=None, api=None):
    res = (api or s.api).post(f"{API}{path}", body or {}, format="json")
    assert res.status_code in ((expect,) if expect else (200, 201)), res.data
    return res.data


def _get(s, path):
    res = s.api.get(f"{API}{path}")
    assert res.status_code == 200, res.data
    return res.data


def _as(s, role):
    user = get_user_model().objects.create_user(email=f"{role}-{uuid.uuid4().hex[:6]}@t.com", password="demo1234", user_kind="staff")
    RestaurantMembership.objects.create(user=user, restaurant=s.restaurant, role=Role.objects.get(code=role))
    return _client(s.restaurant, user)


# --- suppliers -----------------------------------------------------------------------------------


def _bill(s, quantity, cost="10", receive=True):
    body = {"supplier": str(s.supplier.id), "lines": [{"item": str(s.rice.id), "quantity": quantity, "unit_cost": cost}]}
    po = _post(s, "/inventory/purchases/", body)
    if receive:
        _post(s, f"/inventory/purchases/{po['id']}/receive/")
    return PurchaseOrder.objects.get(pk=po["id"])


def _cash(s):
    return _net(s).get("1010", D(0))


def test_one_payment_settles_old_bills_first_and_keeps_the_rest_as_advance(shop):
    first, second = _bill(shop, "10"), _bill(shop, "5")  # ₹100 and ₹50
    body = {"amount": "180", "request_id": str(uuid.uuid4())}
    pay = f"/inventory/suppliers/{shop.supplier.id}/pay/"
    assert D(_post(shop, pay, body)["advance_amount"]) == 30
    _post(shop, pay, body)  # double click
    assert SupplierPayment.objects.count() == 1
    first.refresh_from_db(), second.refresh_from_db()
    assert (first.payment_status, second.payment_status) == ("paid", "paid")
    assert _cash(shop) == -180 and _net(shop)["1160"] == 30
    _assert_agree(shop)

    third = _bill(shop, "8")  # ₹80
    _post(shop, f"/inventory/purchases/{third.id}/use-credit/")
    third.refresh_from_db()
    assert third.pending_amount == 50
    assert _cash(shop) == -180, "using an advance moves no money"
    _assert_agree(shop)
    _post(shop, f"/inventory/purchases/{third.id}/use-credit/", expect=400)

    account = _get(shop, f"/inventory/suppliers/{shop.supplier.id}/statement/")
    assert account["closing"] == account["net"] == 50
    # One payment is one line in the cashbook, however many bills it paid.
    lines = [r for r in cashbook(shop.restaurant, date_from=TODAY(), date_to=TODAY())["rows"] if r["paid"]]
    assert [r["paid"] for r in lines] == [180]


def test_return_credit_pays_another_bill_or_comes_back_as_money(shop):
    paid = _bill(shop, "10")
    _post(shop, f"/inventory/purchases/{paid.id}/settle/", {"amount": "100"})
    ret = _post(
        shop, "/inventory/returns/", {"purchase": str(paid.id), "item": str(shop.rice.id), "quantity": "4", "reason": "Wet"}
    )
    _post(shop, f"/inventory/returns/{ret['id']}/approve/")
    _post(shop, f"/inventory/returns/{ret['id']}/credit/")
    _assert_agree(shop)
    other = _bill(shop, "3")  # ₹30, paid from the ₹40 credit
    _post(shop, f"/inventory/purchases/{other.id}/use-credit/")
    _assert_agree(shop)
    refund = f"/inventory/suppliers/{shop.supplier.id}/refund/"
    _post(shop, refund, {"amount": "11"}, expect=400)
    _post(shop, refund, {"amount": "10"})
    assert _get(shop, f"/inventory/suppliers/{shop.supplier.id}/statement/")["closing"] == 0
    assert _cash(shop) == -90
    _assert_agree(shop)


def test_undoing_a_supplier_payment_brings_the_bills_back(shop):
    bill = _bill(shop, "10")
    path = f"/inventory/suppliers/{shop.supplier.id}"
    payment = _post(shop, f"{path}/pay/", {"amount": "130"})
    _post(shop, f"{path}/undo-payment/", {"payment": payment["id"]}, api=_as(shop, "inventory"), expect=403)
    _post(shop, f"{path}/undo-payment/", {"payment": payment["id"]})
    bill.refresh_from_db()
    assert (bill.amount_paid, bill.payment_status) == (0, "unpaid")
    assert _cash(shop) == 0
    _assert_agree(shop)


def test_same_supplier_is_not_added_twice(shop):
    new = "/inventory/suppliers/"
    _post(shop, new, {"name": "Kochi Flour Mills", "phone": "+91 98470 12345", "gstin": "32abcde1234f1z5"})
    for same in ({"name": "KOCHI flour mills"}, {"name": "X", "phone": "9847012345"}, {"name": "Y", "gstin": "32ABCDE1234F1Z5"}):
        assert _post(shop, new, same, expect=400)["matches"]
    names = [m["name"] for m in _get(shop, "/inventory/suppliers/similar/?name=Kochi flour mill")]
    assert names == ["Kochi Flour Mills"]
    _post(shop, new, {"name": "Kochi Flour Mills", "add_anyway": True})
    assert len(_get(shop, "/inventory/suppliers/?search=98470")) == 1
    other = _shop("People Two")
    assert _get(other, "/inventory/suppliers/similar/?name=Kochi Flour Mills") == []


def test_merging_suppliers_moves_bills_and_advances(shop):
    _bill(shop, "10")
    _post(shop, f"/inventory/suppliers/{shop.supplier.id}/pay/", {"amount": "120"})
    keep = Supplier.objects.create(restaurant=shop.restaurant, name="Nila Stores")
    _post(shop, f"/inventory/suppliers/{keep.id}/merge/", {"extra": str(shop.supplier.id)})
    assert not Supplier.objects.filter(name="Nila").exists()
    account = _get(shop, f"/inventory/suppliers/{keep.id}/statement/")
    assert (account["advance"], account["closing"]) == (20, -20)
    _assert_agree(shop)


# --- bills ---------------------------------------------------------------------------------------


def _category(s):
    return ExpenseCategory.objects.filter(restaurant=s.restaurant, parent__isnull=False, name__icontains="electric").first() or (
        ExpenseCategory.objects.create(restaurant=s.restaurant, name="Electricity")
    )


def test_month_end_bills_keep_their_day():
    rule = RecurringBill(first_due=date(2027, 1, 31), frequency="monthly", interval=1)
    assert list(due_dates(rule, date(2027, 4, 30))) == [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)]
    rule = RecurringBill(first_due=date(2028, 2, 29), frequency="yearly", interval=1)
    assert list(due_dates(rule, date(2029, 3, 1)))[-1] == date(2029, 2, 28)


def test_a_recurring_bill_is_owed_only_after_its_amount_is_confirmed(shop):
    body = {"category": str(_category(shop).id), "payee": "KSEB", "frequency": "monthly", "first_due": str(TODAY())}
    _post(shop, "/expenses/recurring/", body)
    make_upcoming(shop.restaurant), make_upcoming(shop.restaurant)
    bills = _get(shop, "/expenses/bills/")
    assert [b["status"] for b in bills] == ["to_confirm", "upcoming"], "one bill for each due date"
    assert "2400" not in _net(shop), "an upcoming bill is not money owed"
    path = f"/expenses/bills/{bills[0]['id']}"
    _post(shop, f"{path}/pay/", {"amount": "10"}, expect=400)
    _post(shop, f"{path}/confirm/", {}, expect=400)
    _post(shop, f"{path}/confirm/", {"amount": "1840"})
    assert (_net(shop)["2400"], _net(shop)["6200"]) == (-1840, 1840)
    _assert_agree(shop)

    once = {"amount": "1000", "method": "UPI", "request_id": str(uuid.uuid4())}
    _post(shop, f"{path}/pay/", once)
    assert _post(shop, f"{path}/pay/", once)["status"] == "partial"
    _post(shop, f"{path}/pay/", {"amount": "841"}, expect=400)
    paid = _post(shop, f"{path}/pay/", {"amount": "840"})
    assert paid["status"] == "paid" and "2400" not in _net(shop)
    assert _net(shop)["6200"] == 1840, "paying must not add the expense again"
    _assert_agree(shop)
    _post(shop, f"{path}/undo-payment/", {"payment": paid["payments"][0]["id"]})
    _assert_agree(shop)


def test_changing_or_skipping_a_recurring_bill(shop):
    body = {"category": str(_category(shop).id), "payee": "Owner", "amount": "9000", "first_due": str(TODAY() + timedelta(days=2))}
    rule = _post(shop, "/expenses/recurring/", body)
    bills = _get(shop, "/expenses/bills/")
    _post(shop, f"/expenses/bills/{bills[0]['id']}/cancel/")
    res = shop.api.patch(f"{API}/expenses/recurring/{rule['id']}/", {"amount": "9500"}, format="json")
    assert res.status_code == 200
    after = _get(shop, "/expenses/bills/")
    assert bills[0]["id"] not in [b["id"] for b in after], "a skipped bill does not come back"
    assert {D(b["amount"]) for b in after} <= {D("9500")}
    shop.api.delete(f"{API}/expenses/recurring/{rule['id']}/")
    assert _get(shop, "/expenses/bills/") == []


def test_one_time_bill_and_the_payables_total(shop):
    _bill(shop, "10")
    body = {"category": str(_category(shop).id), "payee": "Plumber", "amount": "500", "due_date": str(TODAY() - timedelta(days=1))}
    bill = _post(shop, "/expenses/bills/", body)
    assert bill["status"] == "overdue"
    total = _get(shop, "/expenses/bills/summary/")
    assert (total["total"], total["overdue"], total["suppliers"]["owed"]) == (600, 500, 100)
    _assert_agree(shop)
    _post(shop, f"/expenses/bills/{bill['id']}/cancel/")
    _assert_agree(shop)


# --- attachments ---------------------------------------------------------------------------------


def _photo(name="bill.png"):
    from django.core.files.uploadedfile import SimpleUploadedFile

    data = io.BytesIO()
    Image.new("RGB", (8, 8)).save(data, format="PNG")
    return SimpleUploadedFile(name, data.getvalue(), content_type="image/png")


def test_bill_files_are_checked_and_private(shop, django_capture_on_commit_callbacks):
    from django.core.files.uploadedfile import SimpleUploadedFile

    po = _bill(shop, "1")
    send = lambda file, api=shop.api: api.post(
        f"{API}/attachments/", {"kind": "purchase", "target": str(po.id), "file": file}, format="multipart"
    )
    added = send(_photo())
    assert added.status_code == 201, added.data
    assert send(SimpleUploadedFile("a.pdf", b"%PDF-1.4 bill", content_type="application/pdf")).status_code == 201
    assert send(SimpleUploadedFile("a.png", b"<script>", content_type="image/png")).status_code == 400
    path = f"{API}/attachments/{added.data['id']}/file/"
    opened = shop.api.get(path)
    assert opened["Content-Type"] == "image/png" and b"".join(opened.streaming_content).startswith(b"\x89PNG")
    assert _as(shop, "waiter").get(path).status_code == 403
    other = _shop("People Two")
    assert other.api.get(path).status_code == 404
    assert send(_photo(), other.api).status_code == 400
    assert len(_get(shop, f"/attachments/?kind=purchase&target={po.id}")) == 2
    with django_capture_on_commit_callbacks(execute=True):
        assert shop.api.delete(f"{API}/attachments/{added.data['id']}/").status_code == 204
    assert len(_get(shop, f"/attachments/?kind=purchase&target={po.id}")) == 1


# --- staff ---------------------------------------------------------------------------------------


def _person(s, **extra):
    return StaffProfile.objects.create(restaurant=s.restaurant, **{"name": "Anil", "wage_type": "monthly", "wage_amount": 20000, **extra})


def test_an_advance_is_taken_from_salary_once(shop):
    anil = _person(shop)
    body = {"staff": str(anil.id), "amount": "5000", "request_id": str(uuid.uuid4())}
    _post(shop, "/staff/advances/", body), _post(shop, "/staff/advances/", body)
    assert StaffAdvance.objects.count() == 1
    assert _net(shop)["1170"] == 5000 and "6300" not in _net(shop), "an advance is not an expense yet"
    _assert_agree(shop)
    too_much = {"mode": "manual", "slips": [{"staff": str(anil.id), "gross": "20000", "advance": "6000"}]}
    assert "5000" in _post(shop, "/staff/payroll/generate/", too_much, expect=400)["detail"]
    run = _post(shop, "/staff/payroll/generate/", {"mode": "auto", "deduct_advances": True})
    assert D(run["slips"][0]["net"]) == 15000
    _post(shop, f"/staff/payroll/{run['id']}/approve/")
    net = _net(shop)
    assert (net["6300"], net["2300"]) == (20000, -15000) and "1170" not in net
    _assert_agree(shop)
    _post(shop, f"/staff/payroll/{run['id']}/pay/")
    assert _cash(shop) == -20000
    _assert_agree(shop)
    account = _get(shop, f"/staff/payroll/person/{anil.id}/")
    assert (account["closing"], account["added"], account["taken"], account["advance"]) == (0, 20000, 20000, 0)
    assert _get(shop, "/staff/payroll/report/")["total"]["earned"] == 20000


def test_a_daily_wage_can_be_settled_from_an_advance(shop):
    anil = _person(shop, wage_type="daily", wage_amount=800)
    _post(shop, "/staff/advances/", {"staff": str(anil.id), "amount": "500"})
    wage = _post(shop, "/staff/wages/", {"staff": str(anil.id), "amount": "800"})
    _post(shop, f"/staff/wages/{wage['id']}/approve/")
    settle = f"/staff/wages/{wage['id']}/settle/"
    _post(shop, settle, {"amount": "600", "from_advance": True}, expect=400)
    _post(shop, settle, {"amount": "500", "from_advance": True})
    _post(shop, settle, {"amount": "300"})
    assert _cash(shop) == -800 and "1170" not in _net(shop)
    _assert_agree(shop)


def test_part_payments_sent_twice_count_once(shop):
    """The reply was lost and the form was sent again."""
    anil = _person(shop, wage_type="daily", wage_amount=800)
    wage = _post(shop, "/staff/wages/", {"staff": str(anil.id), "amount": "800"})
    _post(shop, f"/staff/wages/{wage['id']}/approve/")
    once = {"amount": "300", "request_id": str(uuid.uuid4())}
    for _ in range(2):
        assert D(_post(shop, f"/staff/wages/{wage['id']}/settle/", once)["amount_paid"]) == 300
    po = _bill(shop, "10")
    once = {"amount": "40", "request_id": str(uuid.uuid4())}
    for _ in range(2):
        assert D(_post(shop, f"/inventory/purchases/{po.id}/settle/", once)["amount_paid"]) == 40
    other = _bill(shop, "10")
    _post(shop, f"/inventory/purchases/{other.id}/settle/", once, expect=400)
    assert _cash(shop) == -340
    _assert_agree(shop)


def test_returned_and_undone_advances(shop):
    anil = _person(shop)
    first = _post(shop, "/staff/advances/", {"staff": str(anil.id), "amount": "500"})
    _post(shop, "/staff/advances/", {"staff": str(anil.id), "amount": "501", "kind": "returned"}, expect=400)
    _post(shop, "/staff/advances/", {"staff": str(anil.id), "amount": "200", "kind": "returned"})
    assert shop.api.delete(f"{API}/staff/advances/{first['id']}/").status_code == 400
    assert _net(shop)["1170"] == 300
    _assert_agree(shop)
    assert shop.api.delete(f"{API}/staff/employees/{anil.id}/").status_code == 204
    assert StaffAdvance.objects.count() == 2, "removing a person keeps their pay history"


def test_hourly_pay_comes_from_the_hours_worked(shop):
    anil = _person(shop, wage_type="hourly", wage_amount=120)
    now = timezone.now()
    att = Attendance.objects.create(restaurant=shop.restaurant, staff=anil, date=TODAY(), check_in_at=now - timedelta(hours=6, minutes=30))
    assert _post(shop, "/staff/wages/generate/")["created"] == 0, "still at work"
    _post(shop, f"/staff/attendance/{att.id}/check_out/")
    wage = _get(shop, "/staff/wages/")[0]
    assert (D(wage["hours"]), D(wage["amount"])) == (D("6.50"), D("780"))


# --- customer credit -----------------------------------------------------------------------------


def _customer(s, **extra):
    fields = {"name": "Beena", "phone": "9000000001", "credit_enabled": True, **extra}
    return RestaurantCustomer.objects.create(restaurant=s.restaurant, **fields)


def _on_credit(s, customer, **body):
    order = _order(s)  # ₹105
    return order, _post(s, f"/orders/{order.id}/collect_payment/", {"on_credit": True, "customer": str(customer.id), **body})


def test_credit_bills_are_settled_oldest_first(shop):
    beena = _customer(shop)
    first, data = _on_credit(shop, beena)
    assert (data["on_credit"], data["payment_status"], D(data["balance"])) == (True, "unpaid", 105)
    second, data = _on_credit(shop, beena, payments=[{"method": "Cash", "amount": "5"}])
    assert D(data["balance"]) == 100
    path = f"/customers/{beena.id}"
    _post(shop, f"{path}/receive/", {"amount": "206"}, expect=400)
    once = {"amount": "150", "method": "UPI", "request_id": str(uuid.uuid4())}
    _post(shop, f"{path}/receive/", once)
    assert D(_post(shop, f"{path}/receive/", once)["outstanding"]) == 55
    first.refresh_from_db(), second.refresh_from_db()
    assert (first.payment_status, second.payment_status, second.balance) == ("paid", "partial", 55)
    assert _net(shop)["1030"] == 150 and _net(shop)["1100"] == 55
    _assert_agree(shop)
    account = _get(shop, f"{path}/statement/")
    assert (account["added"], account["taken"], account["closing"], account["outstanding"]) == (210, 155, 55, 55)
    report = _get(shop, "/customers/credit-report/")
    assert (report["total"], report["customers"][0]["bills"]) == (55, 1)
    assert D(next(c for c in _get(shop, "/customers/?segment=credit"))["outstanding"]) == 55
    receipt = beena.receipts.get()
    _post(shop, f"{path}/undo-receipt/", {"receipt": str(receipt.id)})
    first.refresh_from_db()
    assert first.payment_status == "unpaid" and credit.outstanding(beena) == 205
    _assert_agree(shop)


def test_credit_needs_permission_and_stops_at_the_limit(shop):
    order = _order(shop)
    path = f"/orders/{order.id}/collect_payment/"
    _post(shop, path, {"on_credit": True}, expect=400)
    stranger = _customer(shop, phone="9000000002", credit_enabled=False, credit_blocked=True)
    _post(shop, path, {"on_credit": True, "customer": str(stranger.id)}, expect=400)
    beena = _customer(shop, credit_limit=200)
    _post(shop, path, {"on_credit": True, "customer": str(beena.id)})
    second = _order(shop)
    body = {"on_credit": True, "customer": str(beena.id)}
    assert "limit" in _post(shop, f"/orders/{second.id}/collect_payment/", body, expect=400)["detail"]
    second.refresh_from_db()
    assert second.payment_status == "unpaid" and not second.on_credit
    cashier = _as(shop, "cashier")
    res = cashier.patch(f"{API}/customers/{beena.id}/", {"credit_limit": "9999"}, format="json")
    assert res.status_code == 400
    assert cashier.patch(f"{API}/customers/{beena.id}/", {"name": "Beena K"}, format="json").status_code == 200
    assert shop.api.delete(f"{API}/customers/{beena.id}/").status_code == 400
    _assert_agree(shop)


def test_a_monthly_statement_is_made_once_and_tracks_later_payments(shop):
    beena = _customer(shop, monthly_statement=True)
    order, _ = _on_credit(shop, beena)
    last_month = TODAY().replace(day=1) - timedelta(days=3)
    Order.objects.filter(pk=order.pk).update(placed_at=timezone.make_aware(timezone.datetime(*last_month.timetuple()[:3], 12)))
    made = credit.issue_monthly_statements(shop.restaurant)
    assert [m.closing for m in made] == [105]
    assert credit.issue_monthly_statements(shop.restaurant) == []
    issued = CustomerStatement.objects.get()
    assert credit.statement_status(issued) == {"left": 105, "status": "unpaid"}
    _on_credit(shop, beena)  # a new bill this month does not change the old statement
    _post(shop, f"/customers/{beena.id}/receive/", {"amount": "105"})
    assert credit.statement_status(issued)["status"] == "paid"
    _post(shop, f"/customers/{beena.id}/issue-statement/", {"month": f"{TODAY():%Y-%m}"}, expect=400)


def test_starting_the_books_later_takes_in_every_balance(shop):
    s = shop.restaurant.settings
    s.books_started_at = None
    s.save()
    anil, beena = _person(shop), _customer(shop)
    _bill(shop, "10")
    _post(shop, f"/inventory/suppliers/{shop.supplier.id}/pay/", {"amount": "130"})
    _post(shop, "/staff/advances/", {"staff": str(anil.id), "amount": "700"})
    _on_credit(shop, beena)
    _post(shop, "/expenses/bills/", {"category": str(_category(shop).id), "payee": "Net", "amount": "999", "due_date": str(TODAY())})
    _post(shop, "/accounting/start/", {"cash": "1000"})
    s.refresh_from_db()
    net = _net(shop)
    assert (net["1160"], net["1170"], net["1100"], net["2400"]) == (30, 700, 105, -999)
    _assert_agree(shop)
    _post(shop, f"/customers/{beena.id}/receive/", {"amount": "105"})
    _post(shop, f"/expenses/bills/{Bill.objects.get().id}/pay/", {"amount": "999"})
    assert _cash(shop) == 1000 + 105 - 999
    _assert_agree(shop)
    assert books.books_status(shop.restaurant)["ok"]
