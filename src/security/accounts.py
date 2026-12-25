"""v1.1 account helpers: email/password normalization and invitation-code hashing."""

from __future__ import annotations

import hashlib
import re
import secrets

_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$")


def normalize_email(email: str) -> str:
    """Canonical lookup key. Existing DB collation is case-insensitive; new data is stored lowercase."""
    return (email or "").strip().lower()


def valid_email(email: str) -> bool:
    """Small, dependency-free validation (not RFC exhaustive; suitable as an API boundary)."""
    return bool(email and len(email) <= 100 and _EMAIL_RE.match(email))


def validate_password(password: str, min_length: int = 8) -> str | None:
    """Return a user-safe error message, or None. bcrypt only consumes up to 72 bytes."""
    if len(password) < min_length:
        return f"密码至少{min_length}位"
    if len(password) > 128 or len(password.encode("utf-8")) > 72:
        return "密码过长（最多72字节）"
    return None


def new_invite_code() -> str:
    return secrets.token_urlsafe(24)


def hash_invite_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()
