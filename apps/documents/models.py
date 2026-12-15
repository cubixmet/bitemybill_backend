import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import models

from apps.common.models import RestaurantOwnedModel


class PrivateStorage(FileSystemStorage):
    """Outside the public media folder. Bills are read only through the API."""

    @property
    def base_location(self):
        return settings.PRIVATE_MEDIA_ROOT

    @property
    def location(self):
        return str(Path(self.base_location).resolve())


def private_storage():
    return PrivateStorage()


def upload_path(attachment, filename):
    # The name people see is kept in the database. On disk it is random.
    return f"{attachment.restaurant_id}/{attachment.kind}/{uuid.uuid4().hex}{Path(filename).suffix.lower()[:6]}"


class Attachment(RestaurantOwnedModel):
    """A photo or PDF of a bill."""

    kind = models.CharField(max_length=16)  # see documents.services.KINDS
    target_id = models.UUIDField()
    file = models.FileField(upload_to=upload_path, storage=private_storage, max_length=200)
    name = models.CharField(max_length=160)
    content_type = models.CharField(max_length=40)
    size = models.PositiveIntegerField()

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["kind", "target_id"])]
