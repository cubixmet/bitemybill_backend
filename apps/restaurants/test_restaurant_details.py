"""Who may change a restaurant's name and details."""

import pytest
from django.contrib.auth import get_user_model

from apps.inventory.test_stock_flow import _client, _shop
from apps.restaurants.models import Restaurant, RestaurantMembership, Role

pytestmark = pytest.mark.django_db


def _staff(shop, code):
    user = get_user_model().objects.create_user(email=f"{code}@t.com", password="demo1234", user_kind="staff")
    RestaurantMembership.objects.create(user=user, restaurant=shop.restaurant, role=Role.objects.get(code=code))
    return user


def _rename(client, shop, **body):
    return client.patch(f"/api/v1/restaurants/{shop.restaurant.id}/", body or {"name": "New name"}, format="json")


@pytest.mark.parametrize("code,status", [("manager", 200), ("cashier", 403), ("waiter", 403), ("kitchen", 403)])
def test_only_settings_editors_change_details(code, status):
    shop = _shop()
    client = _client(_staff(shop, code), shop.restaurant)
    assert _rename(client, shop).status_code == status
    assert Restaurant.objects.get(pk=shop.restaurant.pk).name == ("New name" if status == 200 else "Stock Lab")
    assert client.get(f"/api/v1/restaurants/{shop.restaurant.id}/").status_code == 200


def test_being_owner_elsewhere_does_not_count():
    shop, other = _shop(), _shop("Other place")
    assert _rename(other.api, shop).status_code == 403
    role = Role.objects.get(code="waiter")
    RestaurantMembership.objects.create(user=other.owner, restaurant=shop.restaurant, role=role)
    assert _rename(other.api, shop).status_code == 403
    assert _rename(shop.api, shop).status_code == 200


def test_web_address_and_archiving_are_not_changed_here():
    shop = _shop()
    assert _rename(shop.api, shop, custom_domain="evil.example", is_archived=True).status_code == 200
    saved = Restaurant.objects.get(pk=shop.restaurant.pk)
    assert (saved.custom_domain, saved.is_archived) == ("", False)
