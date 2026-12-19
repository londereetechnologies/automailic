"""Web Push, with no extra dependency: payload encryption (RFC 8291, ``aes128gcm`` from
RFC 8188) and VAPID sender identification (RFC 8292), built on ``cryptography``.

A browser subscription gives us an endpoint URL at its push service plus two keys: the
device's P-256 public key (``p256dh``) and a 16-byte auth secret (``auth``). We encrypt the
payload to those keys, so the push service relays only ciphertext, and sign a short-lived
JWT with this server's VAPID key, so the push service accepts it only from us.
"""

from __future__ import annotations

import base64
import json
import os
import struct
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

RECORD_SIZE = 4096
VAPID_TOKEN_SECONDS = 12 * 3600

# The server POSTs to a URL the browser hands us, so only the known browser push services are
# accepted: an endpoint is never a way to make this server call an arbitrary or internal host.
PUSH_SERVICE_HOST_SUFFIXES = (
    "fcm.googleapis.com",  # Chrome, Edge on Android, most Chromium browsers
    "android.googleapis.com",  # older Chrome subscriptions
    "push.services.mozilla.com",  # Firefox
    "notify.windows.com",  # Edge on Windows (WNS)
    "push.apple.com",  # Safari and installed web apps on iOS / macOS
)


class WebPushError(ValueError):
    """A subscription or payload that can't be used."""


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    value = value.strip()
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError) as exc:  # binascii.Error is a ValueError
        raise WebPushError("not valid base64url") from exc


def check_endpoint(endpoint: str) -> str:
    """Return the endpoint if it is an https URL at a known push service, else raise."""
    parts = urlsplit(endpoint)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise WebPushError("push endpoint must be an https URL")
    if parts.port not in (None, 443):
        raise WebPushError("push endpoint must use the standard https port")
    if not any(host == suffix or host.endswith("." + suffix) for suffix in PUSH_SERVICE_HOST_SUFFIXES):
        raise WebPushError("push endpoint is not a known browser push service")
    if len(endpoint) > 2048:
        raise WebPushError("push endpoint is too long")
    return endpoint


def _public_bytes(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _load_public(raw: bytes) -> ec.EllipticCurvePublicKey:
    if len(raw) != 65 or raw[0] != 0x04:
        raise WebPushError("p256dh must be an uncompressed P-256 point")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError as exc:
        raise WebPushError("p256dh is not a valid P-256 point") from exc


def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def encrypt(
    payload: bytes,
    p256dh: str,
    auth: str,
    *,
    sender_private_key: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """Encrypt ``payload`` for one subscription (RFC 8291 §3, one ``aes128gcm`` record).

    ``sender_private_key`` and ``salt`` are fresh per message; they are parameters only so the
    RFC's worked example can be reproduced in tests.
    """
    ua_public_raw = b64url_decode(p256dh)
    auth_secret = b64url_decode(auth)
    if len(auth_secret) != 16:
        raise WebPushError("auth must be 16 bytes")
    ua_public = _load_public(ua_public_raw)
    as_private = sender_private_key or ec.generate_private_key(ec.SECP256R1())
    as_public_raw = _public_bytes(as_private.public_key())
    salt = salt if salt is not None else os.urandom(16)
    if len(payload) + 17 > RECORD_SIZE:  # 16-byte tag + 1 delimiter byte in one record
        raise WebPushError("push payload is too large")

    ecdh_secret = as_private.exchange(ec.ECDH(), ua_public)
    key_info = b"WebPush: info\x00" + ua_public_raw + as_public_raw
    ikm = _hkdf(auth_secret, ecdh_secret, key_info, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)

    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)  # 0x02: last record
    header = salt + struct.pack("!IB", RECORD_SIZE, len(as_public_raw)) + as_public_raw
    return header + ciphertext


@dataclass(frozen=True)
class VapidKey:
    """This server's VAPID key pair (P-256)."""

    private_key: ec.EllipticCurvePrivateKey

    @classmethod
    def generate(cls) -> VapidKey:
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def from_private_value(cls, value: str) -> VapidKey:
        raw = b64url_decode(value)
        if len(raw) != 32:
            raise WebPushError("VAPID private key must be 32 bytes")
        return cls(ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1()))

    def private_value(self) -> str:
        return b64url_encode(self.private_key.private_numbers().private_value.to_bytes(32, "big"))

    def public_key(self) -> str:
        """The ``applicationServerKey`` browsers subscribe with (base64url, uncompressed)."""
        return b64url_encode(_public_bytes(self.private_key.public_key()))

    def authorization(self, endpoint: str, subject: str, *, now: float | None = None) -> str:
        """The ``Authorization`` header value for a push to ``endpoint`` (RFC 8292 §2-3)."""
        parts = urlsplit(endpoint)
        claims = {
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int((now if now is not None else time.time()) + VAPID_TOKEN_SECONDS),
            "sub": subject,
        }
        signing_input = (
            b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
            + "."
            + b64url_encode(json.dumps(claims, separators=(",", ":")).encode())
        )
        der = self.private_key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"vapid t={signing_input}.{b64url_encode(signature)}, k={self.public_key()}"


def topic_for(key: str) -> str:
    """A ``Topic`` header value (≤32 base64url characters): a newer push with the same topic
    replaces an undelivered older one at the push service."""
    digest = hashes.Hash(hashes.SHA256())
    digest.update(key.encode("utf-8"))
    return b64url_encode(digest.finalize())[:32]


# Unused at runtime; kept beside ``encrypt`` so tests can check a round trip from the device's
# side as well as the RFC's fixed example.
def decrypt(body: bytes, ua_private_key: ec.EllipticCurvePrivateKey, auth: str) -> bytes:
    salt, (record_size, id_len) = body[:16], struct.unpack("!IB", body[16:21])
    as_public_raw = body[21 : 21 + id_len]
    ciphertext = body[21 + id_len :]
    ua_public_raw = _public_bytes(ua_private_key.public_key())
    ecdh_secret = ua_private_key.exchange(ec.ECDH(), _load_public(as_public_raw))
    key_info = b"WebPush: info\x00" + ua_public_raw + as_public_raw
    ikm = _hkdf(b64url_decode(auth), ecdh_secret, key_info, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plaintext = AESGCM(cek).decrypt(nonce, ciphertext, None)
    if record_size < 18:
        raise WebPushError("record size too small")
    return plaintext.rstrip(b"\x00")[:-1]  # drop padding, then the 0x02 delimiter


__all__ = [
    "PUSH_SERVICE_HOST_SUFFIXES",
    "VapidKey",
    "WebPushError",
    "b64url_decode",
    "b64url_encode",
    "check_endpoint",
    "decrypt",
    "encrypt",
    "topic_for",
]
