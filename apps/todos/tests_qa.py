"""QA: free todos + alarm fields (local client scheduling)."""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing.models import CatalogModule
from apps.billing.services import ensure_catalog_and_roles, provision_restaurant

pytestmark = pytest.mark.django_db


def _user(email: str):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    u, _ = User.objects.get_or_create(email=email, defaults={"display_name": email.split("@")[0]})
    u.set_password("demo1234")
    u.save()
    return u


def _login(email: str, restaurant_id) -> APIClient:
    client = APIClient()
    res = client.post("/api/v1/auth/login/", {"identifier": email, "password": "demo1234"}, format="json")
    assert res.status_code == 200, res.content
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access']}", HTTP_X_RESTAURANT_ID=str(restaurant_id))
    return client


@pytest.fixture
def todo_ctx():
    ensure_catalog_and_roles()
    owner = _user("qa.todo.owner@test.com")
    restaurant = provision_restaurant(owner=owner, name="QA Todo Lab")
    return {"restaurant": restaurant, "c": _login("qa.todo.owner@test.com", restaurant.id)}


def test_qa_todos_module_is_free():
    ensure_catalog_and_roles()
    mod = CatalogModule.objects.get(code="todos")
    assert mod.monthly_price == 0


def test_qa_create_complete_and_upcoming_alarms(todo_ctx):
    c = todo_ctx["c"]
    remind = (timezone.now() + timedelta(minutes=30)).isoformat()
    res = c.post(
        "/api/v1/todos/",
        {
            "title": "Check freezer",
            "notes": "Temp log",
            "priority": "high",
            "remind_at": remind,
            "alarm_enabled": True,
        },
        format="json",
    )
    assert res.status_code == 201, res.content
    todo_id = res.data["id"]
    assert res.data["alarm_enabled"] is True

    upcoming = c.get("/api/v1/todos/upcoming_alarms/")
    assert upcoming.status_code == 200
    assert any(t["id"] == todo_id for t in upcoming.data)

    done = c.post(f"/api/v1/todos/{todo_id}/complete/", {}, format="json")
    assert done.status_code == 200
    assert done.data["status"] == "done"
    assert done.data["alarm_enabled"] is False

    upcoming2 = c.get("/api/v1/todos/upcoming_alarms/")
    assert all(t["id"] != todo_id for t in upcoming2.data)


def test_qa_assign_self_and_staff_plus_image(todo_ctx):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from apps.restaurants.models import RestaurantMembership, Role

    c = todo_ctx["c"]
    restaurant = todo_ctx["restaurant"]
    owner = RestaurantMembership.objects.get(restaurant=restaurant, role__code="owner").user
    waiter = _user("qa.todo.waiter@test.com")
    role = Role.objects.get(code="waiter")
    RestaurantMembership.objects.create(user=waiter, restaurant=restaurant, role=role, is_active=True)
    waiter_client = _login("qa.todo.waiter@test.com", restaurant.id)

    self_todo = c.post(
        "/api/v1/todos/",
        {"title": "Owner self task", "assigned_to": str(owner.id)},
        format="json",
    )
    assert self_todo.status_code == 201, self_todo.content
    assert self_todo.data["assigned_to"] == owner.id

    assign_staff = c.post(
        "/api/v1/todos/",
        {"title": "For waiter", "assigned_to": str(waiter.id)},
        format="json",
    )
    assert assign_staff.status_code == 201, assign_staff.content
    assert assign_staff.data["assigned_to"] == waiter.id

    blocked = waiter_client.post(
        "/api/v1/todos/",
        {"title": "Steal owner", "assigned_to": str(owner.id)},
        format="json",
    )
    assert blocked.status_code == 400, blocked.content

    waiter_self = waiter_client.post(
        "/api/v1/todos/",
        {"title": "My prep list"},
        format="json",
    )
    assert waiter_self.status_code == 201, waiter_self.content
    assert waiter_self.data["assigned_to"] == waiter.id

    assignees = c.get("/api/v1/todos/assignees/")
    assert assignees.status_code == 200
    assert assignees.data["can_assign_others"] is True
    assert len(assignees.data["assignees"]) >= 2

    waiter_assignees = waiter_client.get("/api/v1/todos/assignees/")
    assert waiter_assignees.status_code == 200
    assert waiter_assignees.data["can_assign_others"] is False
    assert all(a["is_self"] for a in waiter_assignees.data["assignees"])

    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (8, 8), color=(20, 160, 80)).save(buf, format="PNG")
    png = SimpleUploadedFile("note.png", buf.getvalue(), content_type="image/png")
    with_image = c.post(
        "/api/v1/todos/",
        {"title": "Photo check", "image": png, "assigned_to": str(owner.id)},
        format="multipart",
    )
    assert with_image.status_code == 201, with_image.content
    assert with_image.data.get("image_url")


def test_qa_todos_always_provisioned(todo_ctx):
    from apps.billing.models import RestaurantModule

    assert RestaurantModule.objects.filter(
        restaurant=todo_ctx["restaurant"], module__code="todos", enabled=True
    ).exists()
