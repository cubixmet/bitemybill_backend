"""The activity log: who did what, to which record, and what changed."""

import ipaddress
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

from django.db.models import Model

from apps.audit.models import AuditLog

_SECRET = ("password", "secret", "token", "pin", "key", "otp")
_NAMES = ("number", "name", "title", "label", "code", "payee", "period", "product_name", "reference", "email")
_SKIP = {"id", "restaurant", "created_by", "created_at", "updated_at", "deleted_at", "password"}
_LONG = 160


def client_ip(request):
    """The caller's address. Behind our own proxy that is the last address the proxy added."""
    address = request.META.get("REMOTE_ADDR") or ""
    try:
        own_proxy = ipaddress.ip_address(address).is_private
    except ValueError:
        own_proxy = True
    if own_proxy:
        forwarded = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[-1].strip()
        try:
            address = str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return address or None


def _is_secret(name) -> bool:
    return any(part in _SECRET for part in str(name).lower().split("_"))


def plain(value, name=""):
    """A value the log can keep: no secrets, and no pictures or other long content."""
    if name and _is_secret(name):
        return "hidden" if value else ""
    if isinstance(value, dict):
        return {str(key): plain(item, key) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(item) for item in list(value)[:50]]
    if isinstance(value, Model):
        return label_of(value)
    if isinstance(value, Decimal):
        return f"{value.normalize():f}"
    if isinstance(value, (datetime, date, time, UUID)):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    return text if len(text) <= _LONG else f"{text[:_LONG]}…"


def label_of(instance) -> str:
    """What a person would call this record."""
    if instance is None:
        return ""
    for name in _NAMES:
        value = getattr(instance, name, None)
        if isinstance(value, str) and value:
            return value[:160]
    for name in ("staff", "customer", "supplier", "item", "order", "menu_item", "user", "table", "restaurant"):
        if getattr(instance, f"{name}_id", None):
            return label_of(getattr(instance, name))
    return ""


def snapshot(instance) -> dict:
    """The record's own fields, to compare before and after."""
    return {
        field.name: getattr(instance, field.attname)
        for field in instance._meta.concrete_fields
        if field.name not in _SKIP
    }


def changes_between(instance, before, after) -> dict:
    """{field: [old, new]} with linked records shown by name."""
    changed = {}
    for field in instance._meta.concrete_fields:
        name = field.name
        if name not in before or before[name] == after.get(name):
            continue
        values = [before[name], after[name]]
        if field.is_relation:
            found = field.related_model._base_manager.in_bulk([value for value in values if value])
            values = [label_of(found.get(value)) for value in values]
        changed[name] = [plain(value, name) for value in values]
    return changed


def log_action(request, action: str, instance=None, payload=None, *, label=""):
    restaurant = getattr(request, "restaurant", None)
    AuditLog.objects.create(
        restaurant=restaurant,
        actor=request.user if getattr(request.user, "is_authenticated", False) else None,
        action=action,
        object_type=instance.__class__.__name__ if instance is not None else "",
        object_id=str(getattr(instance, "pk", "") or ""),
        label=(label or label_of(instance))[:160],
        payload=plain(payload or {}),
        ip=client_ip(request),
    )
    # The views below write an entry of their own only when nothing more exact was written.
    getattr(request, "_request", request).activity_logged = True


class ActivityMixin:
    """Every successful change made through a view leaves an entry in the activity log.

    A view that calls `log_action` itself says it better, and then this adds nothing.
    """

    # Changes nobody needs to read about, such as marking an alert as seen.
    quiet = False

    def get_object(self):
        instance = super().get_object()
        if self.request.method not in ("GET", "HEAD", "OPTIONS"):
            self._seen = (instance, snapshot(instance), label_of(instance))
        return instance

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        wrote = request.method in ("POST", "PUT", "PATCH", "DELETE") and response.status_code < 400
        done = getattr(getattr(request, "_request", request), "activity_logged", False)
        if wrote and not done and not self.quiet and getattr(request, "restaurant", None) is not None:
            self._log_change(request, response)
        return response

    def _log_change(self, request, response):
        instance, before, label = getattr(self, "_seen", (None, None, ""))
        queryset = getattr(self, "queryset", None)
        model = queryset.model if queryset is not None else type(instance) if instance is not None else None
        if model is None:
            return
        noun = model._meta.verbose_name.replace(" ", "_")
        action = getattr(self, "action", "") or request.method.lower()
        verb = {"create": "created", "update": "updated", "partial_update": "updated", "destroy": "deleted"}.get(action, action)
        payload = {}
        if instance is None:
            data = response.data if isinstance(response.data, dict) else {}
            if pk := data.get("id"):
                instance = model._base_manager.filter(pk=pk).first()
        elif verb != "deleted":
            now = model._base_manager.filter(pk=instance.pk).first()
            payload = changes_between(now, before, snapshot(now)) if now else {}
            if verb == "updated" and not payload and not request.data:
                return
            payload = {"changes": payload} if payload else {}
        log_action(request, f"{noun}.{verb}", instance, payload, label=label)
