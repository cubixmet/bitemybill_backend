"""One paper for one event, on the right printer, and honest news about what came out."""

import socket
import threading
import uuid
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.billing.services import provision_restaurant
from apps.menu.models import MenuItem
from apps.notifications.models import Notification
from apps.printing import documents, services
from apps.printing.helper import bitemybill_print as program
from apps.printing.models import Printer, PrintJob
from apps.restaurants.models import RestaurantMembership, Role

User = get_user_model()
pytestmark = pytest.mark.django_db
JOBS = "/api/v1/printing/jobs/"


@pytest.fixture
def shop():
    owner = User.objects.create_user(email="boss@print.test", password="demo1234", user_kind="staff")
    restaurant = provision_restaurant(owner=owner, name="Paper & Co")

    def client(user):
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}", HTTP_X_RESTAURANT_ID=str(restaurant.id))
        return api

    def staff(role):
        user = User.objects.create_user(email=f"{role}@print.test", password="demo1234", user_kind="staff")
        RestaurantMembership.objects.create(user=user, restaurant=restaurant, role=Role.objects.get(code=role))
        return client(user)

    helper, key = services.new_helper(restaurant, "Counter")
    dishes = {
        name: MenuItem.objects.create(restaurant=restaurant, name=name, price=Decimal("100"), station=station)
        for name, station in (("ബിരിയാണി", "Grill"), ("Tea", "Drinks"), ("Cake", ""))
    }
    return SimpleNamespace(
        restaurant=restaurant, api=client(owner), staff=staff, helper=helper, dishes=dishes, program=APIClient(HTTP_X_PRINT_KEY=key)
    )


def printer(shop, purpose="kitchen", **more):
    values = {"name": f"{purpose} printer", "connection": "network", "host": "192.168.1.50", **more}
    return Printer.objects.create(restaurant=shop.restaurant, purpose=purpose, **values)


def order(shop, *names):
    items = [{"menu_item": str(shop.dishes[n].pk), "name": n, "quantity": 1, "unit_price": "100"} for n in names]
    return shop.api.post("/api/v1/orders/", {"order_type": "takeaway", "items": items}, format="json").data


def send(shop, made):
    return shop.api.post(f"/api/v1/orders/{made['id']}/send_kot/")


def ask(api, **body):
    return api.post(JOBS, body, format="json")


def names(job):
    return [row["left"] for row in job.document["rows"] if row["t"] == "pair" and "×" in row["left"]]


def test_a_sent_ticket_prints_once(shop, django_capture_on_commit_callbacks):
    printer(shop)
    made = order(shop, "Tea")
    with django_capture_on_commit_callbacks(execute=True):
        send(shop, made)
        send(shop, made)
    job = PrintJob.objects.get()
    assert (job.kind, job.status, names(job)) == ("kot", "waiting", ["1 × Tea"])
    # Asking by hand finds the same job. Only a choice to print again makes a copy, and it says so.
    reply = ask(shop.api, kind="kot", order=made["id"]).data["jobs"]
    assert [row["made"] for row in reply] == [False]
    click = str(uuid.uuid4())
    for _ in range(2):
        ask(shop.api, kind="kot", order=made["id"], again=True, request_id=click)
    assert PrintJob.objects.count() == 2
    copy = PrintJob.objects.get(copy_number=2)
    assert copy.document["rows"][0]["text"].startswith("REPRINT 2")
    ask(shop.api, kind="kot", order=made["id"], again=True, request_id=str(uuid.uuid4()))
    assert PrintJob.objects.filter(copy_number=3).exists()


def test_dishes_go_to_their_station_and_none_is_lost(shop, django_capture_on_commit_callbacks):
    grill = printer(shop, name="A grill", stations=["Grill"])
    bar = printer(shop, name="B bar", stations=["Drinks"])
    with django_capture_on_commit_callbacks(execute=True):
        send(shop, order(shop, "ബിരിയാണി", "Tea", "Cake"))
    got = {job.printer: names(job) for job in PrintJob.objects.all()}
    assert got == {grill: ["1 × ബിരിയാണി", "1 × Cake"], bar: ["1 × Tea"]}


def test_a_bill_prints_when_paid_and_a_changed_bill_is_not_a_copy(shop, django_capture_on_commit_callbacks):
    printer(shop, "bill")
    made = order(shop, "Tea")
    ask(shop.api, kind="bill", order=made["id"])
    with django_capture_on_commit_callbacks(execute=True):
        reply = shop.api.post(f"/api/v1/orders/{made['id']}/collect_payment/", {"payment_mode": "Cash"}, format="json")
    assert reply.status_code == 200
    unpaid, paid = PrintJob.objects.order_by("created_at")
    assert unpaid.copy_number == paid.copy_number == 1
    assert any(row.get("left") == "To pay" for row in unpaid.document["rows"])
    assert any(row.get("left") == "Paid · Cash" for row in paid.document["rows"])


def test_without_a_printer_the_device_opens_its_own_window(shop):
    made = order(shop, "ബിരിയാണി")
    send(shop, made)
    job = ask(shop.api, kind="kot", order=made["id"]).data["jobs"][0]
    assert job["status"] == "shown" and "ബിരിയാണി" in job["page"]["html"]
    again = ask(shop.api, kind="kot", order=made["id"]).data["jobs"][0]
    assert again["made"] is False and "page" not in again
    assert ask(shop.api, kind="kot", order=made["id"], auto=True).data["jobs"] == []


def test_text_from_people_cannot_become_html():
    page = documents.as_html({"rows": [documents.text("<script>x</script>"), documents.pair("<b>", '"')]}, "80")
    assert "<script>" not in page and "<b>" not in page


def test_the_bill_adds_up(shop):
    settings = shop.restaurant.settings
    settings.tax_enabled, settings.tax_rate, settings.tax_name, settings.gstin = True, 5, "GST", "32ABCDE1234F1Z5"
    settings.save()
    made = order(shop, "Tea", "Cake")
    rows = ask(shop.api, kind="bill", order=made["id"]).data
    document = PrintJob.objects.get(pk=rows["jobs"][0]["id"]).document["rows"]
    pairs = {row["left"]: row["right"] for row in document if row["t"] == "pair"}
    assert (pairs["Subtotal"], pairs["CGST 2.5%"], pairs["SGST 2.5%"], pairs["TOTAL"]) == ("200.00", "5.00", "5.00", "₹210.00")
    assert any(row.get("text") == "Tax invoice" for row in document)


def test_the_helper_takes_each_job_once_and_reports(shop, django_capture_on_commit_callbacks):
    printer(shop)
    with django_capture_on_commit_callbacks(execute=True):
        send(shop, order(shop, "Tea"))
    assert APIClient().post("/api/v1/printing/helper/next/").status_code in (401, 403)
    job = shop.program.post("/api/v1/printing/helper/next/").data["job"]
    assert job["host"] == "192.168.1.50" and job["paper"] == "80"
    assert shop.program.post("/api/v1/printing/helper/next/").data["job"] is None
    done = f"/api/v1/printing/helper/jobs/{job['id']}/done/"
    shop.program.post(done, {"ok": False, "error": "The printer is out of paper"}, format="json")
    saved = PrintJob.objects.get()
    assert (saved.status, saved.error) == ("failed", "The printer is out of paper")
    assert Notification.objects.get(kind="print_failed").body.endswith("out of paper")
    # Trying again is the same paper, not a copy.
    assert shop.api.post(f"{JOBS}{saved.pk}/retry/").data["status"] == "waiting"
    assert shop.api.post(f"{JOBS}{saved.pk}/retry/").status_code == 400
    again = shop.program.post("/api/v1/printing/helper/next/").data["job"]
    assert again["id"] == job["id"]
    shop.program.post(done, {"ok": True}, format="json")
    saved.refresh_from_db()
    assert saved.status == "done" and saved.copy_number == 1


def test_a_helper_sees_only_its_own_shop_and_printers(shop):
    other = User.objects.create_user(email="other@print.test", password="demo1234", user_kind="staff")
    elsewhere = provision_restaurant(owner=other, name="Elsewhere")
    theirs = Printer.objects.create(restaurant=elsewhere, purpose="kitchen", name="X", connection="network", host="10.0.0.9")
    services.print_test(theirs)
    second, _ = services.new_helper(shop.restaurant, "Kitchen")
    services.print_test(printer(shop, connection="computer", queue="EPSON", helper=second))
    assert shop.program.post("/api/v1/printing/helper/next/").data["job"] is None
    assert services.next_job(second).title.startswith("Test")


def test_old_jobs_never_print_by_themselves(shop):
    job = services.print_test(printer(shop))
    PrintJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(hours=1))
    assert services.next_job(shop.helper) is None
    assert services.give_up_on_old() == 1
    job.refresh_from_db()
    assert job.status == "failed" and "not running" in job.error


def test_cancelling_tells_the_cooks(shop, django_capture_on_commit_callbacks):
    printer(shop)
    early, late = order(shop, "Tea"), order(shop, "Cake")
    with django_capture_on_commit_callbacks(execute=True):
        send(shop, early)
    services.finish(services.next_job(shop.helper), ok=True)
    with django_capture_on_commit_callbacks(execute=True):
        send(shop, late)
        for made in (early, late):
            shop.api.post(f"/api/v1/orders/{made['id']}/cancel/")
    slips = PrintJob.objects.filter(order=early["id"]).order_by("created_at")
    assert [job.status for job in slips] == ["done", "waiting"]
    assert slips[1].document["rows"][0]["text"] == "CANCELLED"
    assert [job.status for job in PrintJob.objects.filter(order=late["id"])] == ["cancelled"]


def test_who_may_do_what(shop):
    waiter, accountant = shop.staff("waiter"), shop.staff("inventory")
    body = {"name": "K", "purpose": "kitchen", "connection": "network", "host": "10.0.0.4"}
    assert waiter.post("/api/v1/printing/printers/", body, format="json").status_code == 403
    assert waiter.get("/api/v1/printing/helpers/").status_code == 403
    assert waiter.get("/api/v1/printing/printers/").status_code == 200
    made = order(shop, "Tea")
    assert ask(waiter, kind="bill", order=made["id"]).status_code == 201
    assert ask(accountant, kind="bill", order=made["id"]).status_code == 403
    assert shop.api.post("/api/v1/printing/printers/", {**body, "host": ""}, format="json").status_code == 400
    assert shop.api.post("/api/v1/printing/printers/", {**body, "paper": "a4"}, format="json").status_code == 400
    assert shop.api.post("/api/v1/printing/printers/", body, format="json").status_code == 201
    new = shop.api.post("/api/v1/printing/helpers/", {"name": "Office"}, format="json").data
    assert len(new["key"]) > 30
    assert "key" not in shop.api.get("/api/v1/printing/helpers/").data[0]


def fake_printer(answer=None):
    """A network printer. `answer` is its status byte, or None for one that never answers."""
    server = socket.create_server(("127.0.0.1", 0))
    got = bytearray()

    def run():
        connection, _ = server.accept()
        with connection:
            while part := connection.recv(65536):
                got.extend(part)
                if answer is not None and part.startswith(b"\x10\x04"):
                    connection.sendall(bytes([answer]))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return server.getsockname()[1], got, thread


def test_the_program_talks_to_a_printer():
    dots = bytes([0xFF]) * 48 * 200
    data = program.as_commands(dots, 200, "58", True)
    assert data.startswith(b"\x1b\x40\x1d\x76\x30\x00\x30\x00\x80\x00") and data.endswith(b"\x1d\x56\x42\x00")
    port, got, thread = fake_printer()
    program.send_network("127.0.0.1", port, data)
    thread.join(5)
    assert got.endswith(data)
    port, got, thread = fake_printer(answer=0x60)
    with pytest.raises(program.PrintProblem, match="out of paper"):
        program.send_network("127.0.0.1", port, data)
    thread.join(5)
    assert data not in got
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    with pytest.raises(program.PrintProblem, match="No connection"):
        program.send_network("127.0.0.1", port, data)


def test_the_key_is_not_sent_unprotected():
    assert program.safe_address("https://api.example.com/api/v1") and program.safe_address("http://192.168.1.4:8000/api/v1")
    assert not program.safe_address("http://api.example.com/api/v1")


@pytest.mark.skipif(not program.find_browser(), reason="needs Chrome, Edge or Chromium")
def test_the_program_draws_malayalam(monkeypatch, tmp_path):
    monkeypatch.setattr(program, "HOME", tmp_path)
    rows = [documents.text("ബിരിയാണി", bold=True), documents.pair("Total", "₹180.00"), documents.RULE]
    dots, height = program.draw(rows, "80", program.find_browser())
    assert len(dots) == 72 * height
    first = dots[: 72 * 30]
    assert sum(byte.bit_count() for byte in first) > 200
