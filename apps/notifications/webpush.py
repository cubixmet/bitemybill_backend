"""Web Push without a third party: RFC 8291 encryption, RFC 8188 framing and RFC 8292 (VAPID) signing."""

import base64
import hashlib
import os
import time
from functools import lru_cache
from urllib.parse import urlsplit

import jwt
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings

# The push services of Chrome, Edge, Firefox and Safari. A device gives us the address to call,
# so anything else is refused: it could point at a machine inside our own network.
PUSH_HOSTS = ("fcm.googleapis.com", ".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
RECORD_SIZE = 4096
MAX_TEXT = 3000

_point = (serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def allowed_endpoint(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.username:
        return False
    return any(host == name or (name.startswith(".") and host.endswith(name)) for name in PUSH_HOSTS)


def check_keys(p256dh: str, auth: str):
    """Raises ValueError when a device's keys cannot be used."""
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(p256dh))
    if len(unb64(auth)) != 16:
        raise ValueError("Wrong key length")


@lru_cache(maxsize=1)
def server_key() -> ec.EllipticCurvePrivateKey:
    """VAPID_PRIVATE_KEY, or a key made from the app's secret, so push works with no extra setup."""
    if settings.VAPID_PRIVATE_KEY:
        number = int.from_bytes(unb64(settings.VAPID_PRIVATE_KEY), "big")
    else:
        seed = hashlib.sha512(b"vapid:" + settings.SECRET_KEY.encode()).digest()
        order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
        number = int.from_bytes(seed, "big") % (order - 1) + 1
    return ec.derive_private_key(number, ec.SECP256R1())


def public_key() -> str:
    """What a browser needs to subscribe."""
    return b64(server_key().public_key().public_bytes(*_point))


def _hkdf(salt, secret, info, length):
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)


def encrypt(text: bytes, p256dh: str, auth: str, *, sender=None, salt=None) -> bytes:
    """Only the device that gave these keys can read the result. The push service cannot."""
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    theirs = unb64(p256dh)
    ours = sender.public_key().public_bytes(*_point)
    shared = sender.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))
    secret = _hkdf(unb64(auth), shared, b"WebPush: info\x00" + theirs + ours, 32)
    key = _hkdf(salt, secret, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, secret, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(key).encrypt(nonce, text + b"\x02", None)
    return salt + RECORD_SIZE.to_bytes(4, "big") + bytes([len(ours)]) + ours + body


def send(endpoint: str, p256dh: str, auth: str, text: bytes, *, urgent=False) -> int:
    """Hand one message to the device's push service. Returns the HTTP status."""
    if not allowed_endpoint(endpoint):
        return 410
    parts = urlsplit(endpoint)
    claims = {"aud": f"https://{parts.hostname}", "exp": int(time.time()) + 12 * 3600, "sub": settings.VAPID_SUBJECT}
    token = jwt.encode(claims, server_key(), algorithm="ES256")
    headers = {
        "Authorization": f"vapid t={token}, k={public_key()}",
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": "86400",
        "Urgency": "high" if urgent else "normal",
    }
    body = encrypt(text[:MAX_TEXT], p256dh, auth)
    return requests.post(endpoint, data=body, headers=headers, timeout=10, allow_redirects=False).status_code
