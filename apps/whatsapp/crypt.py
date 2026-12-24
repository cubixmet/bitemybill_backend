"""Encrypts access tokens and PINs. The key lives only in the server's .env, apart from Django's own key.

WHATSAPP_TOKEN_KEY may hold several keys with commas between them. The first one encrypts and all of them
decrypt, so a key can be changed without connecting every restaurant again.
"""

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings


class CannotRead(Exception):
    """The key that made this text is gone."""


def _cipher() -> MultiFernet:
    """Raises ValueError when there is no key, or a wrong one."""
    return MultiFernet([Fernet(key.strip()) for key in settings.WHATSAPP_TOKEN_KEY.split(",") if key.strip()])


def key_works() -> bool:
    try:
        _cipher()
    except ValueError:
        return False
    return True


def encrypt(text: str) -> str:
    return _cipher().encrypt(text.encode()).decode()


def decrypt(text: str) -> str:
    try:
        return _cipher().decrypt(text.encode()).decode()
    except InvalidToken:
        raise CannotRead from None
