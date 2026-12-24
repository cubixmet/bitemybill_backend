import secrets

from cryptography.fernet import Fernet
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Print a new WHATSAPP_VERIFY_TOKEN and WHATSAPP_TOKEN_KEY. To change the key later, put the new one before the old."

    def handle(self, *args, **options):
        self.stdout.write(f"WHATSAPP_VERIFY_TOKEN={secrets.token_urlsafe(32)}")
        self.stdout.write(f"WHATSAPP_TOKEN_KEY={Fernet.generate_key().decode()}")
