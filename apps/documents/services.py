from apps.documents.models import Attachment

MAX_SIZE = 10 * 1024 * 1024
MAX_FILES = 10

# kind: (model, permission scope)
KINDS = {
    "purchase": ("inventory.PurchaseOrder", "procurement"),
    "expense": ("expenses.Expense", "expenses"),
    "bill": ("expenses.Bill", "expenses"),
}


def read_type(file) -> str:
    """Look inside the file. The name and the type sent by the browser can lie."""
    from PIL import Image

    head = file.read(1024)
    file.seek(0)
    if b"%PDF-" in head:
        return "application/pdf"
    try:
        with Image.open(file) as image:
            kind = image.format
            image.verify()
    except Exception as exc:
        raise ValueError("Add a photo (JPG, PNG or WebP) or a PDF") from exc
    finally:
        file.seek(0)
    types = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
    if kind not in types:
        raise ValueError("Add a photo (JPG, PNG or WebP) or a PDF")
    return types[kind]


def delete_attachments(kind, record):
    for attachment in Attachment.objects.filter(kind=kind, target_id=record.pk):
        delete_attachment(attachment)


def delete_attachment(attachment):
    from django.db import transaction

    storage, name = attachment.file.storage, attachment.file.name
    attachment.delete()
    # Only after the database agrees, so a failed delete does not lose the file.
    transaction.on_commit(lambda: storage.delete(name))
