"""A message from a restaurant's Contact page reaches that restaurant, and only that one."""

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from rest_framework.test import APIClient

from apps.audit.models import AuditLog
from apps.billing.services import provision_restaurant
from apps.customers.models import CustomerMessage, RestaurantCustomer
from apps.inventory.test_stock_flow import _client
from apps.notifications.models import Notification
from apps.restaurants.models import RestaurantMembership, Role

User = get_user_model()
pytestmark = pytest.mark.django_db
URL = "/api/v1/customers/messages/"
BODY = {"name": "Anu", "phone": "9000000001", "email": "", "text": "Do you cater for 50 people?"}


@pytest.fixture(autouse=True)
def fresh_limits():
    cache.clear()
    yield
    cache.clear()


def shop(name):
    owner = User.objects.create_user(email=f"{name}@msg.test", password="Test-pass-1", user_kind="staff")
    return owner, provision_restaurant(owner=owner, name=name, modules=["orders", "customers"])


def write(restaurant, **changes):
    return APIClient().post(f"/api/v1/storefront/{restaurant.slug}/contact/", {**BODY, **changes}, format="json")


def test_the_right_restaurant_gets_it():
    owner, mine = shop("mine")
    other_owner, other = shop("other")
    assert write(mine).status_code == 201
    [row] = _client(owner, mine).get(URL).data
    assert (row["name"], row["text"], row["answered_at"]) == ("Anu", BODY["text"], None)
    assert _client(other_owner, other).get(URL).data == []
    assert _client(other_owner, other).patch(f"{URL}{row['id']}/", {"answered": True}, format="json").status_code == 404
    alert = Notification.objects.get(kind="customer_message")
    assert alert.restaurant == mine and "cater for 50" in alert.body


def test_answering_is_noted_and_the_words_stay():
    owner, mine = shop("mine")
    write(mine)
    client, message = _client(owner, mine), CustomerMessage.objects.get()
    done = client.patch(f"{URL}{message.pk}/", {"answered": True, "text": "changed"}, format="json")
    assert done.status_code == 200 and done.data["answered_at"] and done.data["text"] == BODY["text"]
    assert AuditLog.objects.filter(restaurant=mine, action="customer_message.updated").exists()
    again = client.patch(f"{URL}{message.pk}/", {"answered": False}, format="json")
    assert again.data["answered_at"] is None
    assert client.post(URL, BODY, format="json").status_code == 405
    assert client.delete(f"{URL}{message.pk}/").status_code == 204


def test_only_roles_with_customers_read_them():
    _, mine = shop("mine")
    write(mine)
    cook = User.objects.create_user(email="cook@msg.test", password="Test-pass-1", user_kind="staff")
    role = Role.objects.create(restaurant=mine, name="No customers", code="no-customers")
    RestaurantMembership.objects.create(user=cook, restaurant=mine, role=role)
    assert _client(cook, mine).get(URL).status_code == 403


def test_a_stranger_cannot_change_a_customer_or_flood_the_restaurant():
    _, mine = shop("mine")
    known = RestaurantCustomer.objects.create(restaurant=mine, name="Real Name", phone=BODY["phone"])
    assert write(mine, text="").status_code == 400
    assert write(mine, text="x" * 2001).status_code == 400
    assert write(mine, phone="").status_code == 400
    assert [write(mine).status_code for _ in range(8)] == [201] * 7 + [429]
    known.refresh_from_db()
    assert known.name == "Real Name" and RestaurantCustomer.objects.count() == 1


def test_no_messages_for_a_closed_restaurant():
    _, mine = shop("mine")
    mine.is_archived = True
    mine.save()
    assert write(mine).status_code == 404
