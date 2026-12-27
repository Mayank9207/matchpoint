from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from app.config import get_settings


_OTP_KEY_DOMAIN = b"matchpoint/otp/v1"


def _derive_otp_key() -> bytes:
    """Derive a domain-separated OTP HMAC key from the root JWT secret."""
    secret = get_settings().jwt_secret.encode("utf-8")
    return hmac.new(secret, _OTP_KEY_DOMAIN, hashlib.sha256).digest()


def generate_otp() -> str:
    length = get_settings().otp_length
    upper = 10 ** length
    return str(secrets.randbelow(upper)).zfill(length)


def hash_otp(code: str, user_id: str) -> str:
    key = _derive_otp_key()
    message = f"{user_id}\x00{code}".encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify_otp(code: str, hashed: str, user_id: str) -> bool:
    return hmac.compare_digest(hash_otp(code, user_id), hashed)


def otp_expiry() -> datetime:
    minutes = get_settings().otp_expire_minutes
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)
