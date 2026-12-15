import os

from django.core.management.base import BaseCommand

from apps.notifications.webpush import b64


class Command(BaseCommand):
    help = "Print a new VAPID_PRIVATE_KEY for push alerts. Changing it makes every device allow alerts again."

    def handle(self, *args, **options):
        self.stdout.write(f"VAPID_PRIVATE_KEY={b64(os.urandom(31).rjust(32, bytes([1])))}")
