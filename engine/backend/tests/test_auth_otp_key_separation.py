"""Guards for OTP HMAC domain separation and per-user binding (issue #11)."""
from __future__ import annotations

import ast
import hashlib
import hmac
from pathlib import Path

from app.auth.otp_utils import _derive_otp_key, hash_otp, verify_otp
from app.config import get_settings


def test_otp_key_differs_from_jwt_secret() -> None:
    raw_secret = get_settings().jwt_secret.encode("utf-8")
    derived_key = _derive_otp_key()

    assert derived_key != raw_secret
    assert derived_key == hmac.new(raw_secret, b"matchpoint/otp/v1", hashlib.sha256).digest()


def test_otp_hash_differs_from_raw_jwt_secret_hmac() -> None:
    raw_secret = get_settings().jwt_secret.encode("utf-8")
    code = "123456"
    user_id = "64b7f8c2e1a2b3c4d5e6f7a8"

    got = hash_otp(code, user_id)
    unsalted_raw = hmac.new(raw_secret, code.encode("utf-8"), hashlib.sha256).hexdigest()
    bound_raw = hmac.new(
        raw_secret, f"{user_id}\x00{code}".encode("utf-8"), hashlib.sha256
    ).hexdigest()

    assert got != unsalted_raw
    assert got != bound_raw


def test_otp_hash_is_user_scoped() -> None:
    code = "123456"
    user_a = "64b7f8c2e1a2b3c4d5e6f7a8"
    user_b = "64b7f8c2e1a2b3c4d5e6f7a9"

    hash_a = hash_otp(code, user_a)
    hash_b = hash_otp(code, user_b)

    assert hash_a != hash_b
    assert verify_otp(code, hash_a, user_a) is True
    assert verify_otp(code, hash_a, user_b) is False
    assert verify_otp(code, hash_b, user_b) is True
    assert verify_otp(code, hash_b, user_a) is False


def test_verify_otp_rejects_wrong_code_and_ambiguous_boundaries() -> None:
    user_id = "user-12"
    code = "3456"
    hashed = hash_otp(code, user_id)

    assert verify_otp(code, hashed, user_id) is True
    assert verify_otp("0000", hashed, user_id) is False
    assert hash_otp("3456", "user-12") != hash_otp("23456", "user-1")


def test_changing_jwt_secret_changes_derived_otp_key(monkeypatch) -> None:
    get_settings.cache_clear()
    try:
        monkeypatch.setenv("JWT_SECRET", "first-test-secret-value")
        key_1 = _derive_otp_key()
        get_settings.cache_clear()
        monkeypatch.setenv("JWT_SECRET", "second-test-secret-value")
        key_2 = _derive_otp_key()
        assert key_1 != key_2
    finally:
        get_settings.cache_clear()


def test_routes_pass_user_id_to_otp_helpers() -> None:
    routes_path = Path(__file__).resolve().parents[1] / "app" / "auth" / "routes.py"
    tree = ast.parse(routes_path.read_text(encoding="utf-8"), filename=str(routes_path))

    hash_calls = []
    verify_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "hash_otp":
                hash_calls.append(node)
            elif node.func.id == "verify_otp":
                verify_calls.append(node)

    assert len(hash_calls) == 1
    assert len(verify_calls) == 1
    assert len(hash_calls[0].args) == 2
    assert len(verify_calls[0].args) == 3
