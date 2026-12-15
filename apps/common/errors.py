"""Turns a service's ValueError into a message the screen can show."""

from contextlib import contextmanager

from rest_framework.exceptions import ValidationError


@contextmanager
def friendly_errors():
    try:
        yield
    except ValueError as exc:
        raise ValidationError({"detail": str(exc)}) from exc
