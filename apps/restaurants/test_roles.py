"""Owner is fixed. Every other role belongs to its restaurant."""

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from apps.audit.models import AuditLog
from apps.billing.services import provision_restaurant, unique_slug
from apps.inventory.test_stock_flow import _client, _shop
from apps.restaurants.models import RestaurantMembership, Role

pytestmark = pytest.mark.django_db
ROLES, MEMBERS = "/api/v1/restaurants/roles/", "/api/v1/restaurants/memberships/"


@pytest.fixture
def shop():
    return _shop()


def _role(shop, name):
    return Role.objects.get(restaurant=shop.restaurant, name=name)


def _person(shop, role, email=None):
    role = role if isinstance(role, Role) else _role(shop, role)
    user = get_user_model().objects.create_user(
        email=email or f"{role.code}@t.com", password="demo1234", user_kind="staff"
    )
    member = RestaurantMembership.objects.create(user=user, restaurant=shop.restaurant, role=role)
    member.api = _client(user, shop.restaurant)
    return member


def _owner(shop):
    return RestaurantMembership.objects.get(restaurant=shop.restaurant, user=shop.owner)


def _set(api, member, **body):
    return api.patch(f"{MEMBERS}{member.pk}/", body, format="json")


def test_each_restaurant_has_its_own_roles(shop):
    other = _shop("Other")
    names = [r["name"] for r in shop.api.get(ROLES).data]
    assert names[0] == "Owner" and len(names) == 8
    cashier = _role(shop, "Cashier")
    res = shop.api.patch(f"{ROLES}{cashier.pk}/", {"name": "Counter", "permissions": ["billing:Create"]}, format="json")
    assert res.status_code == 200, res.data
    assert res.data["permissions"] == ["billing:View", "billing:Create"], "View comes with the rest"
    assert _role(other, "Cashier").grants() > {("pos", "Create")}
    theirs = _role(other, "Cashier")
    assert shop.api.patch(f"{ROLES}{theirs.pk}/", {"name": "x"}, format="json").status_code == 404
    log = AuditLog.objects.get(action="role.permissions_changed")
    assert "pos:Create" in log.payload["removed"]


def test_changes_to_a_role_take_effect_at_once(shop):
    person = _person(shop, "Waiter")
    assert person.api.get("/api/v1/inventory/items/").status_code == 403
    waiter = _role(shop, "Waiter")
    shop.api.patch(f"{ROLES}{waiter.pk}/", {"permissions": ["inventory:View"]}, format="json")
    assert person.api.get("/api/v1/inventory/items/").status_code == 200
    assert person.api.get("/api/v1/orders/").status_code == 403
    mine = person.api.get("/api/v1/restaurants/").data[0]
    assert (mine["role_name"], mine["permissions"]) == ("Waiter", ["inventory:View"])
    assert len(shop.api.get("/api/v1/restaurants/").data[0]["permissions"]) == 27 * 9


def test_make_and_remove_a_role(shop):
    made = shop.api.post(ROLES, {"name": "Captain", "permissions": ["tables:Edit"]}, format="json")
    assert made.status_code == 201, made.data
    role = Role.objects.get(pk=made.data["id"])
    assert role.restaurant == shop.restaurant
    person = _person(shop, role)
    assert "1 person has" in shop.api.delete(f"{ROLES}{role.pk}/").data["detail"]
    assert _set(shop.api, person, role=str(_role(shop, "Waiter").pk)).status_code == 200
    assert shop.api.delete(f"{ROLES}{role.pk}/").status_code == 204
    for body in ({"name": "owner"}, {"name": "waiter"}, {"name": ""}, {"name": "X", "permissions": ["menu:Fly"]}, {"name": "X", "permissions": ["menu"]}):
        assert shop.api.post(ROLES, body, format="json").status_code == 400, body


def test_the_owner_role_is_fixed(shop):
    owner = Role.objects.get(code="owner")
    assert shop.api.patch(f"{ROLES}{owner.pk}/", {"permissions": []}, format="json").status_code == 404
    assert shop.api.delete(f"{ROLES}{owner.pk}/").status_code == 404
    assert shop.api.get(ROLES).data[0]["fixed"] is True


def test_only_an_owner_changes_roles(shop):
    manager = _person(shop, "Manager")
    assert manager.api.get(ROLES).status_code == 200
    assert manager.api.post(ROLES, {"name": "X"}, format="json").status_code == 403
    assert manager.api.patch(f"{ROLES}{manager.role_id}/", {"permissions": ["payroll:View"]}, format="json").status_code == 403


def test_a_manager_cannot_reach_owner(shop):
    manager, cashier, owner = _person(shop, "Manager"), _person(shop, "Cashier"), _owner(shop)
    top = str(owner.role_id)
    assert _set(manager.api, manager, role=top).status_code == 403
    assert _set(manager.api, cashier, role=top).status_code == 403
    assert _set(manager.api, owner, role=str(cashier.role_id)).status_code == 403
    assert _set(manager.api, owner, is_active=False).status_code == 403
    assert manager.api.delete(f"{MEMBERS}{owner.pk}/").status_code == 403
    invite = {"name": "O", "email": shop.owner.email, "role": "waiter"}
    assert manager.api.post(f"{MEMBERS}invite/", invite, format="json").status_code == 403
    assert manager.api.post(MEMBERS, {"user": str(cashier.user_id), "role": top}, format="json").status_code == 403
    assert _set(manager.api, cashier, user=str(manager.user_id)).status_code == 200
    cashier.refresh_from_db()
    assert cashier.user_id != manager.user_id, "a membership stays with its person"
    # More than the manager's own role, though not owner.
    assert _set(manager.api, manager, role=str(_role(shop, "Accountant").pk)).status_code == 403
    assert _set(manager.api, cashier, role=str(_role(shop, "Waiter").pk)).status_code == 200


def test_roles_of_elsewhere_cannot_be_given(shop):
    cashier = _person(shop, "Cashier")
    for role in (_role(_shop("Other"), "Cashier"), Role.objects.get(code="manager")):
        assert _set(shop.api, cashier, role=str(role.pk)).status_code == 400


def test_there_is_always_an_owner(shop):
    owner, manager = _owner(shop), _person(shop, "Manager")
    assert _set(shop.api, owner, role=str(manager.role_id)).status_code == 400
    assert _set(shop.api, owner, is_active=False).status_code == 400
    assert shop.api.delete(f"{MEMBERS}{owner.pk}/").status_code == 400
    assert _set(shop.api, manager, role=str(owner.role_id)).status_code == 200
    assert _set(shop.api, owner, role=str(_role(shop, "Manager").pk)).status_code == 200


def test_invite_uses_the_restaurants_role(shop):
    with patch("apps.restaurants.views.send_set_password_email"):
        for n, role in enumerate(("waiter", _role(shop, "Cashier").code, "owner")):
            res = shop.api.post(f"{MEMBERS}invite/", {"name": "N", "email": f"n{n}@t.com", "role": role}, format="json")
            assert res.status_code == 201, res.data
    given = RestaurantMembership.objects.filter(user__email__startswith="n").order_by("user__email")
    assert [m.role.name for m in given] == ["Waiter", "Cashier", "Owner"]
    assert given[0].role.restaurant == shop.restaurant


def test_old_restaurants_move_to_their_own_roles(shop):
    Role.objects.filter(restaurant=shop.restaurant).delete()
    person = _person(shop, Role.objects.get(code="waiter"))
    call_command("create_restaurant_roles")
    call_command("create_restaurant_roles")
    person.refresh_from_db()
    assert person.role == _role(shop, "Waiter")
    assert _owner(shop).role.code == "owner"
    assert Role.objects.filter(restaurant=shop.restaurant).count() == 7


def test_web_address_fits_in_a_host_name():
    owner = get_user_model().objects.create_user(email="o@t.com", password="demo1234", user_kind="staff")
    shop = provision_restaurant(owner=owner, name="The_Very Long " * 8)
    label = shop.pwa_host.split(".")[0]
    assert len(label) <= 63 and "_" not in label
    assert unique_slug("മലബാർ") == "restaurant"
